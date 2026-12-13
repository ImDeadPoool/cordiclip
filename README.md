# CordiClip — Online Video Highlight Clipper

CordiClip is a full-stack web application that accepts an online video link (YouTube, Vimeo, TikTok, Instagram, X, or direct `.mp4` URLs), fetches the video, reviews its content to locate standout highlight moments, lets you preview and fine-tune start/end trims, and outputs downloadable `.mp4` clips.

## Features

- **Link Fetching (`yt-dlp` + direct HTTP)**: Supports major video platforms (with Deno EJS extraction for YouTube) as well as direct `.mp4` / `.webm` / `.mov` links.
- **Hybrid Highlight Review**:
  - **Gemini AI Multimodal Review** (`google-genai`, default `gemini-2.5-flash`): Uploads the video (or a compact proxy for large files) so Gemini inspects both visuals and speech to pick self-contained highlights with titles, scores, reasons, and hook quotes.
  - **Local FFmpeg Analyzer Fallback**: Analyzes per-second audio RMS energy bursts, speech pause boundaries (`silencedetect`), and visual scene transitions (`select=gt(scene,...)`) when no Gemini key is set or offline mode is chosen.
- **Interactive Trim & Custom Clipping**: Preview every highlight MP4 in the browser, fine-tune start/end sliders to re-cut any clip, inspect the full video to cut extra manual clips, and download individual MP4s or a `.zip` archive of all clips.

## Running Locally

1. Copy `.env.example` to `.env` and optionally add `GEMINI_API_KEY=...` (or enter a key in the **AI & Settings** modal in the UI).
2. Start the server:

```powershell
.\.venv\Scripts\python.exe run.py
```

3. Open `http://127.0.0.1:8000` in your browser.

## Deploying Online from GitHub

Because CordiClip runs Python, `ffmpeg`, `yt-dlp`, and `deno` on the backend, it cannot run on static-only GitHub Pages directly. Instead, this repo includes a `Dockerfile` and `render.yaml` so you can deploy it straight from GitHub:

- **Render (Blueprint / Docker)**: In the Render dashboard, click **New + → Blueprint** (or **Web Service**), connect this GitHub repository, and Render will automatically detect `render.yaml` / `Dockerfile`. Optionally set `GEMINI_API_KEY` in Environment Variables.
- **Railway**: Click **New Project → Deploy from GitHub repo** and Railway builds directly from `Dockerfile`.
- **Hugging Face Spaces**: Create a **Docker** Space and push/mirror this repo (set `PORT=7860` in Space Variables if needed).

## Running Tests

```powershell
.\.venv\Scripts\pytest.exe -v
```
