"""Frame-accurate MP4 highlight clipping, thumbnails, and ZIP bundling."""

from __future__ import annotations

import zipfile
from pathlib import Path

from app.config import Settings
from app.models import AspectRatioMode, HighlightClip
from app.utils import run_command_checked


def build_video_filter(aspect_ratio: AspectRatioMode, source_height: int = 0) -> str:
    """Build the FFmpeg video filter for original framing or 9:16 center-cropped portrait."""
    if aspect_ratio == "portrait_9_16":
        if source_height >= 1080:
            target_w, target_h = 1080, 1920
        else:
            target_w, target_h = 720, 1280
        return (
            f"scale={target_w}:{target_h}:force_original_aspect_ratio=increase:flags=lanczos,"
            f"crop={target_w}:{target_h},setsar=1"
        )
    return "scale=trunc(iw/2)*2:trunc(ih/2)*2"


def render_clip_mp4(
    source_path: Path,
    out_mp4: Path,
    thumb_path: Path,
    start_sec: float,
    end_sec: float,
    has_audio: bool,
    settings: Settings,
    aspect_ratio: AspectRatioMode = "original",
    source_height: int = 0,
) -> int:
    """Cut an H.264/AAC MP4 clip with faststart metadata and generate a poster thumbnail."""
    if not settings.ffmpeg_bin:
        raise RuntimeError("FFmpeg is not installed on this system.")

    duration = round(end_sec - start_sec, 3)
    if duration < 0.8:
        raise ValueError("Clip duration must be at least 0.8 seconds.")

    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    thumb_path.parent.mkdir(parents=True, exist_ok=True)

    vf_filter = build_video_filter(aspect_ratio, source_height)
    temp_mp4 = out_mp4.with_suffix(".tmp.mp4")
    cmd = [
        settings.ffmpeg_bin,
        "-y",
        "-v",
        "error",
        "-ss",
        f"{start_sec:.3f}",
        "-i",
        str(source_path),
        "-t",
        f"{duration:.3f}",
        "-vf",
        vf_filter,
        "-c:v",
        "libx264",
        "-preset",
        "fast",
        "-crf",
        "20",
        "-pix_fmt",
        "yuv420p",
    ]
    if has_audio:
        cmd.extend(["-c:a", "aac", "-b:a", "160k"])
    else:
        cmd.append("-an")
    cmd.extend(["-movflags", "+faststart", str(temp_mp4)])

    run_command_checked(cmd, timeout=300, error_prefix="Failed to cut MP4 highlight clip")
    temp_mp4.replace(out_mp4)

    # Best-effort thumbnail generation from ~35% into the clip
    thumb_offset = min(duration * 0.35, max(0.1, duration - 0.2))
    thumb_cmd = [
        settings.ffmpeg_bin,
        "-y",
        "-v",
        "error",
        "-ss",
        f"{start_sec + thumb_offset:.3f}",
        "-i",
        str(source_path),
        "-vf",
        vf_filter,
        "-frames:v",
        "1",
        "-q:v",
        "3",
        str(thumb_path),
    ]
    try:
        run_command_checked(thumb_cmd, timeout=45, error_prefix="Thumbnail extraction failed")
    except Exception:
        pass

    return out_mp4.stat().st_size


def build_clips_zip(clips_dir: Path, clips: list[HighlightClip], zip_path: Path) -> Path:
    """Create a ZIP bundle containing all rendered highlight MP4 clips."""
    temp_zip = zip_path.with_suffix(".tmp.zip")
    with zipfile.ZipFile(temp_zip, "w", compression=zipfile.ZIP_STORED) as zf:
        for clip in clips:
            clip_file = clips_dir / clip.filename
            if clip_file.is_file():
                zf.write(clip_file, arcname=clip.filename)
    temp_zip.replace(zip_path)
    return zip_path
