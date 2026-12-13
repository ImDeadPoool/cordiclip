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

### Note on YouTube Links from Cloud Servers

YouTube frequently blocks unauthenticated requests from shared cloud/datacenter IP addresses (like Render or Railway) with `Failed to extract any player response` or bot checks. Two ways around this:
1. **Set `YTDLP_COOKIES` on your host**: Export YouTube cookies in Netscape `cookies.txt` format (from an incognito browser session logged into a secondary Google account) and paste the base64-encoded or raw contents into the `YTDLP_COOKIES` environment variable.
2. **Use from your phone over home Wi-Fi**: Run the server on your PC with `HOST=0.0.0.0` (`$env:HOST="0.0.0.0"; .\.venv\Scripts\python.exe run.py`) and open `http://<your-pc-lan-ip>:8000` on your phone so downloads use your residential internet IP.

## Running Tests

```powershell
.\.venv\Scripts\pytest.exe -v
```
