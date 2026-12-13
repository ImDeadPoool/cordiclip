"""Video fetching (yt-dlp + direct HTTP MP4 download) and ffprobe inspection."""

from __future__ import annotations

import base64
import binascii
import json
import re
import subprocess
from pathlib import Path
from typing import Callable
from urllib.parse import unquote, urlparse

import httpx

from app.config import Settings
from app.models import VideoMetadata
from app.utils import run_command_checked, subprocess_kwargs

DIRECT_VIDEO_EXTENSIONS = {".mp4", ".mov", ".m4v", ".webm", ".mkv", ".avi"}
PROGRESS_RE = re.compile(r"\[download\]\s+(\d+(?:\.\d+)?)%")

ProgressCallback = Callable[[int, str], None]


def _parse_fps(rate_str: str | None) -> float:
    """Parse an ffprobe frame rate fraction like '30000/1001' into a float."""
    if not rate_str or rate_str == "0/0":
        return 30.0
    if "/" in rate_str:
        num_s, den_s = rate_str.split("/", 1)
        try:
            num = float(num_s)
            den = float(den_s)
            if den > 0:
                fps = num / den
                return round(fps, 3) if fps > 0 else 30.0
        except ValueError:
            return 30.0
    try:
        val = float(rate_str)
        return round(val, 3) if val > 0 else 30.0
    except ValueError:
        return 30.0


def probe_video(file_path: Path, settings: Settings) -> dict:
    """Inspect a local video file with ffprobe and return technical details."""
    if not settings.ffprobe_bin:
        raise RuntimeError("ffprobe was not found on this system.")
    if not file_path.is_file():
        raise FileNotFoundError(f"Video file not found: {file_path}")

    proc = run_command_checked(
        [
            settings.ffprobe_bin,
            "-v",
            "quiet",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(file_path),
        ],
        timeout=60,
        error_prefix="Failed to inspect downloaded video",
    )
    data = json.loads(proc.stdout or "{}")
    streams = data.get("streams") or []
    fmt = data.get("format") or {}

    video_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    if not video_stream:
        raise ValueError("The fetched URL did not contain a playable video stream.")

    has_audio = any(s.get("codec_type") == "audio" for s in streams)

    duration_raw = fmt.get("duration") or video_stream.get("duration") or "0"
    try:
        duration_sec = float(duration_raw)
    except (TypeError, ValueError):
        duration_sec = 0.0

    if duration_sec <= 0.2:
        raise ValueError("The fetched video has zero or unreadable duration.")

    if duration_sec > settings.max_video_duration_sec:
        raise ValueError(
            f"Video duration ({duration_sec:.0f}s) exceeds configured limit ({settings.max_video_duration_sec}s)."
        )

    width = int(video_stream.get("width") or 0)
    height = int(video_stream.get("height") or 0)
    fps = _parse_fps(video_stream.get("avg_frame_rate") or video_stream.get("r_frame_rate"))
    file_size = file_path.stat().st_size

    return {
        "duration_sec": round(duration_sec, 3),
        "width": width,
        "height": height,
        "fps": fps,
        "has_audio": has_audio,
        "file_size_bytes": file_size,
    }


def _looks_like_direct_video(url: str) -> tuple[bool, str]:
    """Check via URL extension or HTTP HEAD whether the URL points directly to a video file."""
    parsed = urlparse(url)
    path_lower = parsed.path.lower()
    for ext in DIRECT_VIDEO_EXTENSIONS:
        if path_lower.endswith(ext):
            return True, ext

    try:
        with httpx.Client(follow_redirects=True, timeout=10.0) as client:
            resp = client.head(url, headers={"User-Agent": "Mozilla/5.0"})
            content_type = (resp.headers.get("content-type") or "").lower()
            if content_type.startswith("video/"):
                subtype = content_type.split("/", 1)[1].split(";")[0].strip()
                ext_map = {
                    "mp4": ".mp4",
                    "webm": ".webm",
                    "quicktime": ".mov",
                    "x-matroska": ".mkv",
                }
                return True, ext_map.get(subtype, ".mp4")
    except Exception:
        pass
    return False, ".mp4"


def _download_direct_http(
    url: str,
    dest_dir: Path,
    ext: str,
    settings: Settings,
    on_progress: ProgressCallback | None,
) -> tuple[Path, str, str]:
    """Stream a direct video URL to disk with size guard and progress updates."""
    parsed = urlparse(url)
    raw_name = Path(unquote(parsed.path)).stem or "online_video"
    title = re.sub(r"[_-]+", " ", raw_name).strip() or "Online Video"
    target_path = dest_dir / f"source{ext}"
    max_bytes = settings.max_download_mb * 1024 * 1024

    with httpx.Client(follow_redirects=True, timeout=httpx.Timeout(30.0, read=120.0)) as client:
        with client.stream("GET", url, headers={"User-Agent": "Mozilla/5.0"}) as resp:
            if resp.status_code >= 400:
                raise ValueError(f"Video URL returned HTTP {resp.status_code}.")
            content_type = (resp.headers.get("content-type") or "").lower()
            if "text/html" in content_type:
                raise ValueError("URL returned an HTML page instead of a direct video stream.")

            total = int(resp.headers.get("content-length") or 0)
            if total and total > max_bytes:
                raise ValueError(f"Video size exceeds {settings.max_download_mb} MB limit.")

            downloaded = 0
            last_pct = -1
            with target_path.open("wb") as handle:
                for chunk in resp.iter_bytes(chunk_size=1024 * 256):
                    if not chunk:
                        continue
                    downloaded += len(chunk)
                    if downloaded > max_bytes:
                        raise ValueError(f"Video size exceeds {settings.max_download_mb} MB limit.")
                    handle.write(chunk)
                    if on_progress and total > 0:
                        pct = min(99, int((downloaded / total) * 100))
                        if pct >= last_pct + 4:
                            last_pct = pct
                            on_progress(pct, f"Downloading video file ({pct}%)...")

    return target_path, title, "direct"


def _find_downloaded_source(dest_dir: Path) -> Path | None:
    """Find the primary downloaded source media file in a job directory."""
    ignored_suffixes = {".json", ".part", ".ytdl", ".jpg", ".jpeg", ".png", ".webp", ".vtt", ".srt"}
    candidates = [
        p
        for p in dest_dir.iterdir()
        if p.is_file()
        and p.name.startswith("source")
        and p.suffix.lower() not in ignored_suffixes
        and p.stat().st_size > 0
    ]
    if not candidates:
        return None
    mp4s = [c for c in candidates if c.suffix.lower() == ".mp4"]
    return mp4s[0] if mp4s else sorted(candidates, key=lambda p: p.stat().st_size, reverse=True)[0]


def _prepare_cookies_file(dest_dir: Path, settings: Settings) -> tuple[Path | None, bool]:
    """Resolve an optional Netscape cookies.txt path from YTDLP_COOKIES_FILE or YTDLP_COOKIES."""
    if settings.ytdlp_cookies_file:
        cookie_path = Path(settings.ytdlp_cookies_file)
        if cookie_path.is_file():
            return cookie_path, False

    raw = (settings.ytdlp_cookies_content or "").strip()
    if not raw:
        return None, False

    decoded = raw
    if "youtube.com" not in raw and "\t" not in raw:
        try:
            decoded = base64.b64decode(raw, validate=True).decode("utf-8")
        except (binascii.Error, UnicodeDecodeError):
            decoded = raw

    temp_cookies = dest_dir / ".cookies.txt"
    temp_cookies.write_text(decoded, encoding="utf-8")
    return temp_cookies, True


def _run_ytdlp_attempt(
    url: str,
    dest_dir: Path,
    settings: Settings,
    on_progress: ProgressCallback | None,
    cookies_path: Path | None,
    player_clients: str | None = None,
) -> tuple[int, list[str]]:
    """Invoke yt-dlp once and stream download progress percentages."""
    assert settings.ytdlp_bin is not None
    out_template = str(dest_dir / "source.%(ext)s")
    args = [
        settings.ytdlp_bin,
        "--no-playlist",
        "--newline",
        "--progress",
        "--write-info-json",
        "--no-warnings",
        "--merge-output-format",
        "mp4",
        "-f",
        "bv*[vcodec^=avc1][height<=1080]+ba[acodec^=mp4a]/bv*[height<=1080]+ba/b[height<=1080]/best",
        "-o",
        out_template,
    ]
    if settings.ffmpeg_bin:
        args.extend(["--ffmpeg-location", str(Path(settings.ffmpeg_bin).parent)])
    if settings.deno_bin:
        args.extend(["--js-runtimes", f"deno:{settings.deno_bin}"])
    if cookies_path:
        args.extend(["--cookies", str(cookies_path)])
    if player_clients:
        args.extend(["--extractor-args", f"youtube:player_client={player_clients}"])
    args.append(url)

    proc = subprocess.Popen(
        args,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        **subprocess_kwargs(),
    )

    lines_tail: list[str] = []
    last_pct = -1
    assert proc.stdout is not None
    for line in proc.stdout:
        stripped = line.strip()
        if stripped:
            lines_tail.append(stripped)
            if len(lines_tail) > 25:
                lines_tail.pop(0)
        match = PROGRESS_RE.search(stripped)
        if match and on_progress:
            pct = min(98, int(float(match.group(1))))
            if pct >= last_pct + 3:
                last_pct = pct
                on_progress(pct, f"Fetching online video ({pct}%)...")

    returncode = proc.wait(timeout=900)
    return returncode, lines_tail


def _format_ytdlp_error(lines_tail: list[str], returncode: int) -> str:
    """Turn common YouTube datacenter block errors into an actionable explanation."""
    raw = " | ".join(lines_tail[-4:]) or f"yt-dlp exited with code {returncode}"
    lower = raw.lower()
    if any(
        marker in lower
        for marker in (
            "failed to extract any player response",
            "sign in to confirm",
            "confirm you're not a bot",
            "not a bot",
        )
    ):
        return (
            "YouTube blocked extraction from this server's IP (common on cloud hosts like Render/Railway). "
            "To fix this: set YTDLP_COOKIES in your host environment variables, OR run CordiClip on your home "
            "PC/Wi-Fi (HOST=0.0.0.0) and open it on your phone. Direct .mp4 links also work without restriction. "
            f"[Details: {raw}]"
        )
    return f"Could not download video from link: {raw}"


def _download_with_ytdlp(
    url: str,
    dest_dir: Path,
    settings: Settings,
    on_progress: ProgressCallback | None,
) -> tuple[Path, str, str, list[dict]]:
    """Fetch an online platform video using yt-dlp and return path, title, extractor, and chapters."""
    if not settings.ytdlp_bin:
        raise RuntimeError(
            "yt-dlp is not installed. Install yt-dlp to download videos from YouTube/platforms, "
            "or paste a direct .mp4 URL."
        )

    cookies_path, created_temp_cookies = _prepare_cookies_file(dest_dir, settings)
    try:
        returncode, lines_tail = _run_ytdlp_attempt(
            url, dest_dir, settings, on_progress, cookies_path
        )
        if returncode != 0:
            joined = " ".join(lines_tail).lower()
            is_youtube_block = (
                "failed to extract any player response" in joined
                or "sign in to confirm" in joined
                or "not a bot" in joined
            )
            if is_youtube_block:
                if on_progress:
                    on_progress(8, "Retrying extraction with alternate YouTube client...")
                returncode, lines_tail = _run_ytdlp_attempt(
                    url,
                    dest_dir,
                    settings,
                    on_progress,
                    cookies_path,
                    player_clients="android_vr,ios,mweb,web",
                )

        if returncode != 0:
            raise ValueError(_format_ytdlp_error(lines_tail, returncode))
    finally:
        if created_temp_cookies and cookies_path and cookies_path.exists():
            try:
                cookies_path.unlink()
            except Exception:
                pass

    source_path = _find_downloaded_source(dest_dir)
    if not source_path:
        raise ValueError("Download completed, but no playable video file was produced.")

    title = "Online Video"
    extractor = "platform"
    chapters: list[dict] = []
    info_files = list(dest_dir.glob("source*.info.json"))
    if info_files:
        try:
            info = json.loads(info_files[0].read_text(encoding="utf-8", errors="replace"))
            title = (info.get("title") or title).strip()
            extractor = (info.get("extractor_key") or info.get("extractor") or extractor).lower()
            chapters = info.get("chapters") or []
        except Exception:
            pass

    return source_path, title, extractor, chapters


def fetch_video(
    url: str,
    job_dir: Path,
    settings: Settings,
    on_progress: ProgressCallback | None = None,
) -> tuple[Path, VideoMetadata, list[dict]]:
    """Fetch an online video (direct file or platform link) and probe its technical metadata."""
    job_dir.mkdir(parents=True, exist_ok=True)
    is_direct, ext = _looks_like_direct_video(url)
    chapters: list[dict] = []

    if is_direct:
        if on_progress:
            on_progress(5, "Connecting to direct video URL...")
        try:
            source_path, title, extractor = _download_direct_http(url, job_dir, ext, settings, on_progress)
        except ValueError as direct_err:
            # Fallback to yt-dlp if direct stream failed (e.g., redirected platform URL)
            if settings.ytdlp_bin:
                source_path, title, extractor, chapters = _download_with_ytdlp(
                    url, job_dir, settings, on_progress
                )
            else:
                raise direct_err
    else:
        if on_progress:
            on_progress(5, "Resolving video stream from link...")
        source_path, title, extractor, chapters = _download_with_ytdlp(
            url, job_dir, settings, on_progress
        )

    if on_progress:
        on_progress(99, "Inspecting video streams and duration...")

    probe = probe_video(source_path, settings)
    metadata = VideoMetadata(
        title=title,
        source_url=url,
        extractor=extractor,
        duration_sec=probe["duration_sec"],
        width=probe["width"],
        height=probe["height"],
        fps=probe["fps"],
        has_audio=probe["has_audio"],
        file_size_bytes=probe["file_size_bytes"],
    )
    return source_path, metadata, chapters
