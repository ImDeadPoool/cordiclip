"""Application configuration and external binary discovery."""

from __future__ import annotations

import os
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")

DATA_DIR = BASE_DIR / "data"
JOBS_DIR = DATA_DIR / "jobs"
STATIC_DIR = BASE_DIR / "static"

JOBS_DIR.mkdir(parents=True, exist_ok=True)


def _find_winget_binary(exe_name: str, package_prefix: str) -> str | None:
    """Locate an executable inside Windows WinGet package directories."""
    local_app_data = os.environ.get("LOCALAPPDATA")
    if not local_app_data:
        return None
    packages_dir = Path(local_app_data) / "Microsoft" / "WinGet" / "Packages"
    if not packages_dir.exists():
        return None
    for pkg_dir in packages_dir.glob(f"{package_prefix}*"):
        for match in pkg_dir.rglob(exe_name):
            if match.is_file():
                return str(match)
    return None


def find_binary(name: str, winget_prefix: str | None = None) -> str | None:
    """Find a binary on PATH, inside the active venv, or in WinGet packages."""
    found = shutil.which(name)
    if found:
        return found

    exe_name = f"{name}.exe" if os.name == "nt" and not name.endswith(".exe") else name
    venv_candidate = Path(sys.executable).parent / exe_name
    if venv_candidate.is_file():
        return str(venv_candidate)

    if winget_prefix:
        winget_found = _find_winget_binary(exe_name, winget_prefix)
        if winget_found:
            return winget_found

    if os.name == "nt":
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            link_candidate = Path(local_app_data) / "Microsoft" / "WinGet" / "Links" / exe_name
            if link_candidate.is_file():
                return str(link_candidate)
    return None


@dataclass(frozen=True)
class Settings:
    """Runtime settings for CordiClip."""

    host: str
    port: int
    gemini_api_key: str | None
    gemini_model: str
    max_video_duration_sec: int
    max_download_mb: int
    ffmpeg_bin: str | None
    ffprobe_bin: str | None
    ytdlp_bin: str | None
    deno_bin: str | None
    ytdlp_cookies_file: str | None
    ytdlp_cookies_content: str | None


def get_settings() -> Settings:
    """Build current settings snapshot from environment and binary paths."""
    return Settings(
        host=os.environ.get("HOST", "127.0.0.1"),
        port=int(os.environ.get("PORT", "8000")),
        gemini_api_key=os.environ.get("GEMINI_API_KEY") or None,
        gemini_model=os.environ.get("GEMINI_MODEL", "gemini-2.5-flash"),
        max_video_duration_sec=int(os.environ.get("MAX_VIDEO_DURATION_SEC", "7200")),
        max_download_mb=int(os.environ.get("MAX_DOWNLOAD_MB", "2048")),
        ffmpeg_bin=find_binary("ffmpeg", "Gyan.FFmpeg"),
        ffprobe_bin=find_binary("ffprobe", "Gyan.FFmpeg"),
        ytdlp_bin=find_binary("yt-dlp", "yt-dlp.yt-dlp"),
        deno_bin=find_binary("deno", "DenoLand.Deno"),
        ytdlp_cookies_file=os.environ.get("YTDLP_COOKIES_FILE") or None,
        ytdlp_cookies_content=os.environ.get("YTDLP_COOKIES") or None,
    )
