"""Pydantic schemas for video jobs, highlights, and API endpoints."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

AnalysisMode = Literal["auto", "gemini", "local"]
AspectRatioMode = Literal["original", "portrait_9_16"]
JobStatus = Literal["queued", "downloading", "analyzing", "clipping", "completed", "failed"]
ClipSource = Literal["gemini", "local", "manual"]


class CreateJobRequest(BaseModel):
    """Payload to start fetching, reviewing, and clipping an online video."""

    url: str = Field(..., min_length=4, max_length=2048)
    clip_count: int = Field(default=4, ge=1, le=12)
    min_clip_sec: float = Field(default=12.0, ge=3.0, le=120.0)
    max_clip_sec: float = Field(default=45.0, ge=5.0, le=300.0)
    analysis_mode: AnalysisMode = "auto"
    aspect_ratio: AspectRatioMode = "original"
    gemini_api_key: str | None = Field(default=None, max_length=512)


class TrimClipRequest(BaseModel):
    """Payload to update a highlight clip's boundaries and re-render its MP4."""

    start_sec: float = Field(..., ge=0.0)
    end_sec: float = Field(..., gt=0.0)
    title: str | None = Field(default=None, max_length=120)
    aspect_ratio: AspectRatioMode | None = None


class CustomClipRequest(BaseModel):
    """Payload to create an additional manual MP4 clip from the fetched video."""

    start_sec: float = Field(..., ge=0.0)
    end_sec: float = Field(..., gt=0.0)
    title: str = Field(default="Custom Highlight", min_length=1, max_length=120)
    aspect_ratio: AspectRatioMode = "original"


class VideoMetadata(BaseModel):
    """Technical and descriptive metadata extracted from the fetched video."""

    title: str
    source_url: str
    extractor: str
    duration_sec: float
    width: int
    height: int
    fps: float
    has_audio: bool
    file_size_bytes: int


class HighlightClip(BaseModel):
    """A single reviewed highlight clip rendered as a downloadable MP4."""

    id: str
    index: int
    title: str
    reason: str
    category: str
    score: int = Field(..., ge=1, le=100)
    start_sec: float
    end_sec: float
    duration_sec: float
    hook_quote: str | None = None
    filename: str
    file_size_bytes: int = 0
    version: int = 1
    source: ClipSource = "local"
    aspect_ratio: AspectRatioMode = "original"


class JobRecord(BaseModel):
    """Full status and result payload for a video clipping job."""

    job_id: str
    url: str
    status: JobStatus
    progress: int = Field(default=0, ge=0, le=100)
    stage_label: str
    detail: str
    created_at: str
    updated_at: str
    requested_clip_count: int
    min_clip_sec: float
    max_clip_sec: float
    analysis_mode: AnalysisMode
    aspect_ratio: AspectRatioMode = "original"
    engine_used: str | None = None
    video_summary: str | None = None
    fallback_note: str | None = None
    error: str | None = None
    metadata: VideoMetadata | None = None
    clips: list[HighlightClip] = Field(default_factory=list)


class SystemCapabilities(BaseModel):
    """Availability of local tools and AI configuration."""

    ffmpeg_ready: bool
    ffprobe_ready: bool
    ytdlp_ready: bool
    deno_ready: bool
    server_gemini_key_configured: bool
    gemini_model: str
