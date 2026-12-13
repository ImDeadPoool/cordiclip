"""Shared utilities for URL validation, filename safety, and subprocesses."""

from __future__ import annotations

import os
import re
import subprocess
from datetime import datetime, timezone
from urllib.parse import urlparse

BLOCKED_HOSTS = {
    "169.254.169.254",
    "metadata.google.internal",
    "metadata.azure.internal",
}


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).isoformat()


def validate_video_url(raw_url: str) -> str:
    """Validate and normalize an incoming online video URL."""
    url = raw_url.strip()
    if not url:
        raise ValueError("Please paste a video URL.")

    parsed = urlparse(url)
    if parsed.scheme.lower() not in {"http", "https"}:
        raise ValueError("Only http:// and https:// video URLs are supported.")
    if not parsed.netloc or not parsed.hostname:
        raise ValueError("The URL appears incomplete. Please include a valid domain.")

    hostname = parsed.hostname.lower()
    if hostname in BLOCKED_HOSTS:
        raise ValueError("This host is not permitted.")

    return url


def slugify_filename(text: str, max_len: int = 50) -> str:
    """Convert arbitrary text into a safe ASCII filename segment."""
    cleaned = re.sub(r"[^a-zA-Z0-9]+", "_", text).strip("_").lower()
    if not cleaned:
        return "clip"
    return cleaned[:max_len].strip("_") or "clip"


def format_timestamp(seconds: float) -> str:
    """Format seconds as MM:SS or HH:MM:SS."""
    total = max(0, int(round(seconds)))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours > 0:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def subprocess_kwargs() -> dict:
    """Return platform-appropriate subprocess keyword arguments."""
    kwargs: dict = {}
    if os.name == "nt" and hasattr(subprocess, "CREATE_NO_WINDOW"):
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    return kwargs


def run_command_checked(
    args: list[str],
    timeout: int = 300,
    error_prefix: str = "Command failed",
) -> subprocess.CompletedProcess[str]:
    """Run a subprocess capturing UTF-8 text output and raising ValueError on failure."""
    proc = subprocess.run(
        args,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        **subprocess_kwargs(),
    )
    if proc.returncode != 0:
        stderr_tail = (proc.stderr or proc.stdout or "").strip()[-800:]
        raise ValueError(f"{error_prefix}: {stderr_tail or f'exit code {proc.returncode}'}")
    return proc
