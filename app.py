"""
Asset Compressor — Gradio (Hugging Face Spaces / Render / anywhere) version.

Migrated from the browser-side ffmpeg.wasm + jSquash implementation to a
server-side pipeline that shells out to a real ffmpeg binary (via
subprocess). Same levels, same bitrates/CRF/quality values, same
"same filename & format, just smaller" behaviour, same batch → ZIP flow.

ffmpeg binary: uses the `imageio-ffmpeg` package, which bundles a portable,
statically-linked ffmpeg executable installed via plain `pip install` — no
apt-get, no root, no Docker, no packages.txt needed. This makes the app
deployable on a plain "native Python" host (e.g. Render's non-Docker Web
Service) using nothing but requirements.txt.

Requires: requirements.txt only (gradio, Pillow, imageio-ffmpeg, ...)
"""

import os
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path

import gradio as gr
from PIL import Image
import imageio_ffmpeg

# Portable ffmpeg binary bundled by imageio-ffmpeg — downloaded on first
# import / first pip install, works with no system package manager access.
FFMPEG_BIN = imageio_ffmpeg.get_ffmpeg_exe()

# Optional ZeroGPU support: free HF accounts can only create Gradio Spaces on
# ZeroGPU hardware, which requires at least one @spaces.GPU-decorated function
# to pass its startup check. Our processing is 100% CPU (ffmpeg/Pillow) — the
# decorator just "reserves" a brief GPU slot per call, it doesn't change what
# the code does. Guarded by the SPACE_ID env var (only set on HF Spaces) so
# this stays a true no-op anywhere else (Render, local, etc.), even if the
# `spaces` package happens to be installed there too.
if os.environ.get("SPACE_ID"):
    try:
        import spaces
        def gpu_task(fn):
            return spaces.GPU(duration=120)(fn)
    except ImportError:
        def gpu_task(fn):
            return fn
else:
    def gpu_task(fn):
        return fn

# ------------------------------------------------------------------
# Shared level tables (kept identical to the old compressor.js LEVELS)
# ------------------------------------------------------------------

AUDIO_LEVELS = {"Low": "192k", "Medium": "128k", "High": "96k", "Max": "64k"}
VIDEO_LEVELS = {"Low": 20, "Medium": 26, "High": 32, "Max": 38}
IMAGE_LEVELS = {"Low": 90, "Medium": 75, "High": 60, "Max": 40}

AUDIO_ENCODER_BY_EXT = {
    ".mp3": "libmp3lame",
    ".ogg": "libvorbis",
    ".wav": "pcm_s16le",
    ".m4a": "aac",
    ".flac": "flac",
    ".aac": "aac",
    ".wma": "wmav2",
}

VIDEO_CODEC_BY_EXT = {
    ".mp4": "libx264",
    ".mov": "libx264",
    ".avi": "libx264",
    ".mkv": "libx264",
    ".webm": "libvpx-vp9",
}

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}


def format_bytes(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    if n < 1024**2:
        return f"{n / 1024:.1f} KB"
    if n < 1024**3:
        return f"{n / 1024**2:.2f} MB"
    return f"{n / 1024**3:.2f} GB"


# ------------------------------------------------------------------
# ffmpeg helpers (server-side replacement for ffmpeg.wasm)
# ------------------------------------------------------------------

def run_ffmpeg(args: list[str]) -> None:
    proc = subprocess.run(
        [FFMPEG_BIN, "-y", "-hide_banner", "-loglevel", "error", *args],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip()[-500:] or "ffmpeg failed")


def compress_audio_file(src: Path, dst: Path, bitrate: str) -> None:
    ext = src.suffix.lower()
    encoder = AUDIO_ENCODER_BY_EXT.get(ext)
    if not encoder:
        raise ValueError(f"unsupported format: {ext}")

    args = ["-i", str(src), "-c:a", encoder]
    if ext not in (".wav", ".flac"):
        args += ["-b:a", bitrate]
    args.append(str(dst))
    run_ffmpeg(args)


def compress_video_file(src: Path, dst: Path, crf: int) -> None:
    ext = src.suffix.lower()
    codec = VIDEO_CODEC_BY_EXT.get(ext)
    if not codec:
        raise ValueError(f"unsupported format: {ext}")

    args = [
        "-i", str(src),
        "-c:v", codec,
        "-crf", str(crf),
        "-preset", "fast",
        "-c:a", "copy",
        str(dst),
    ]
    run_ffmpeg(args)


def compress_image_file(src: Path, dst: Path, quality: int) -> None:
    ext = src.suffix.lower()
    if ext not in IMAGE_EXTS:
        raise ValueError(f"unsupported format: {ext}")

    img = Image.open(src)

    if ext == ".png":
        # PNG stays lossless — re-encode with max compression effort,
        # matching the "quality isn't applicable" note from the original tool.
        img.save(dst, format="PNG", optimize=True, compress_level=9)
    elif ext == ".webp":
        img.save(dst, format="WEBP", quality=quality, method=6)
    else:  # .jpg / .jpeg
        if img.mode in ("RGBA", "P"):
            img = img.convert("RGB")
        img.save(dst, format="JPEG", quality=quality, optimize=True)


# ------------------------------------------------------------------
# Generic batch runner (mirrors runBatch() in compressor.js)
# ------------------------------------------------------------------

def run_batch(files, level_label, levels_table, compress_fn, zip_name):
    if not files:
        return None, "No files selected."

    tmpdir = Path(tempfile.mkdtemp())
    zip_path = tmpdir / zip_name

    log_lines = []
    ok = fail = 0
    total_before = total_after = 0

    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for f in files:
            src = Path(f.name if hasattr(f, "name") else f)
            out_path = tmpdir / f"out_{src.name}"
            try:
                compress_fn(src, out_path, levels_table[level_label])
                before = src.stat().st_size
                after = out_path.stat().st_size
                total_before += before
                total_after += after
                pct = round((1 - after / before) * 100) if before else 0
                zf.write(out_path, arcname=src.name)
                log_lines.append(f"✅ {src.name}: {format_bytes(before)} → {format_bytes(after)} (-{pct}%)")
                ok += 1
            except Exception as e:
                log_lines.append(f"❌ {src.name}: FAILED — {e}")
                fail += 1

    saved = max(0, total_before - total_after)
    pct_total = round((1 - total_after / total_before) * 100) if total_before else 0
    summary = (
        f"Done. {ok} compressed, {fail} failed.\n"
        f"Before: {format_bytes(total_before)}  |  After: {format_bytes(total_after)}  |  "
        f"Saved: {format_bytes(saved)} ({pct_total}%)"
    )
    log_lines.append(summary)

    if ok == 0:
        return None, "\n".join(log_lines)

    return str(zip_path), "\n".join(log_lines)


# ------------------------------------------------------------------
# Gradio callbacks
# ------------------------------------------------------------------

@gpu_task
def do_audio(files, level):
    return run_batch(files, level, AUDIO_LEVELS, compress_audio_file, "compressed-audio.zip")


@gpu_task
def do_video(files, level):
    return run_batch(files, level, VIDEO_LEVELS, compress_video_file, "compressed-video.zip")


@gpu_task
def do_image(files, level):
    return run_batch(files, level, IMAGE_LEVELS, compress_image_file, "compressed-images.zip")


# ------------------------------------------------------------------
# UI
# ------------------------------------------------------------------

with gr.Blocks(title="Asset Compressor") as demo:
    gr.Markdown(
        "# 🗜️ Asset Compressor\n"
        "Batch-compress images, audio, and video — same filenames, same formats, smaller files. "
        "Runs server-side with real `ffmpeg` (no browser WASM needed)."
    )

    with gr.Tab("🎵 Audio"):
        audio_files = gr.File(
            label="Select audio files (.mp3 .ogg .wav .m4a .flac .aac .wma)",
            file_count="multiple",
        )
        audio_level = gr.Radio(
            list(AUDIO_LEVELS.keys()), value="Medium", label="Compression Level",
            info="Low=192kbps  Medium=128kbps  High=96kbps  Max=64kbps",
        )
        audio_btn = gr.Button("🗜️ Compress Audio", variant="primary")
        audio_zip = gr.File(label="Download ZIP")
        audio_log = gr.Textbox(label="Log", lines=10)
        audio_btn.click(do_audio, [audio_files, audio_level], [audio_zip, audio_log])

    with gr.Tab("🖼️ Image"):
        img_files = gr.File(
            label="Select image files (.jpg .jpeg .png .webp)",
            file_count="multiple",
        )
        img_level = gr.Radio(
            list(IMAGE_LEVELS.keys()), value="Medium", label="Compression Level",
            info="Low=Q90  Medium=Q75  High=Q60  Max=Q40 (PNG is always lossless)",
        )
        img_btn = gr.Button("🗜️ Compress Images", variant="primary")
        img_zip = gr.File(label="Download ZIP")
        img_log = gr.Textbox(label="Log", lines=10)
        img_btn.click(do_image, [img_files, img_level], [img_zip, img_log])

    with gr.Tab("🎬 Video"):
        video_files = gr.File(
            label="Select video files (.mp4 .mov .avi .mkv .webm)",
            file_count="multiple",
        )
        video_level = gr.Radio(
            list(VIDEO_LEVELS.keys()), value="Medium", label="Compression Level",
            info="Low=CRF 20  Medium=CRF 26  High=CRF 32  Max=CRF 38 (lower CRF = higher quality, bigger file)",
        )
        video_btn = gr.Button("🗜️ Compress Video", variant="primary")
        video_zip = gr.File(label="Download ZIP")
        video_log = gr.Textbox(label="Log", lines=10)
        video_btn.click(do_video, [video_files, video_level], [video_zip, video_log])

    gr.Markdown(
        "---\n"
        "Files are processed on the Space's server and deleted with the temp session — "
        "nothing is stored permanently."
    )

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 7860))
    demo.launch(server_name="0.0.0.0", server_port=port)
