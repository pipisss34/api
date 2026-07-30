---
title: Asset Compressor
emoji: 🗜️
colorFrom: green
colorTo: blue
sdk: gradio
sdk_version: 5.9.1
app_file: app.py
pinned: false
---

# Asset Compressor

Batch-compress images, audio, and video with real server-side `ffmpeg`
(migrated from the original browser-only `ffmpeg.wasm` version).

- **Audio**: bitrate levels (192k / 128k / 96k / 64k)
- **Image**: JPEG/WebP quality levels, lossless PNG re-encode
- **Video**: CRF levels (20 / 26 / 32 / 38), H.264/VP9

Upload multiple files, pick a level, hit compress — you get a ZIP back
with the same filenames and formats, just smaller.
