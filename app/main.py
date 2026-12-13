"""FastAPI server exposing the video highlight clipping API and web UI."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from app.config import STATIC_DIR, get_settings
from app.job_manager import JobManager
from app.models import (
    CreateJobRequest,
    CustomClipRequest,
    HighlightClip,
    JobRecord,
    SystemCapabilities,
    TrimClipRequest,
)

app = FastAPI(title="CordiClip — AI Video Highlight Clipper", version="1.0.0")
job_manager = JobManager()

if STATIC_DIR.is_dir():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/", response_class=HTMLResponse)
def serve_home() -> HTMLResponse:
    """Serve the main CordiClip web interface."""
    index_path = STATIC_DIR / "index.html"
    if not index_path.is_file():
        raise HTTPException(status_code=500, detail="Frontend index.html is missing.")
    return HTMLResponse(index_path.read_text(encoding="utf-8"))


@app.get("/health")
def health_check() -> dict[str, str]:
    """Container health check endpoint for cloud hosts."""
    return {"status": "ok"}


@app.get("/api/capabilities", response_model=SystemCapabilities)
def get_capabilities() -> SystemCapabilities:
    """Report installed media binaries and Gemini configuration status."""
    s = get_settings()
    return SystemCapabilities(
        ffmpeg_ready=bool(s.ffmpeg_bin),
        ffprobe_ready=bool(s.ffprobe_bin),
        ytdlp_ready=bool(s.ytdlp_bin),
        deno_ready=bool(s.deno_bin),
        server_gemini_key_configured=bool(s.gemini_api_key),
        gemini_model=s.gemini_model,
    )


@app.get("/api/jobs", response_model=list[JobRecord])
def list_jobs() -> list[JobRecord]:
    """List recent video highlight jobs."""
    return job_manager.list_jobs()


@app.post("/api/jobs", response_model=JobRecord, status_code=201)
def create_job(req: CreateJobRequest) -> JobRecord:
    """Submit an online video URL to fetch, review for highlights, and clip into MP4s."""
    try:
        return job_manager.create_job(req)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.get("/api/jobs/{job_id}", response_model=JobRecord)
def get_job(job_id: str) -> JobRecord:
    """Fetch current job status, metadata, and generated highlight clips."""
    job = job_manager.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found.")
    return job


@app.get("/api/jobs/{job_id}/events")
async def stream_job_events(job_id: str) -> StreamingResponse:
    """Server-Sent Events stream for real-time job progress updates."""
    if not job_manager.get_job(job_id):
        raise HTTPException(status_code=404, detail="Job not found.")

    async def event_generator():
        last_payload = None
        while True:
            job = job_manager.get_job(job_id)
            if not job:
                break
            payload = job.model_dump_json()
            if payload != last_payload:
                last_payload = payload
                yield f"data: {payload}\n\n"
            if job.status in {"completed", "failed"}:
                break
            await asyncio.sleep(0.6)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/api/jobs/{job_id}/source")
def stream_source_video(job_id: str) -> FileResponse:
    """Stream the fetched source video for full-timeline inspection."""
    job = job_manager.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found.")
    source_path = job_manager.get_source_path(job_id)
    if not source_path or not source_path.is_file():
        raise HTTPException(status_code=404, detail="Source video not found.")
    media_type = "video/mp4" if source_path.suffix.lower() == ".mp4" else "application/octet-stream"
    return FileResponse(path=source_path, media_type=media_type)


@app.get("/api/jobs/{job_id}/clips/{clip_id}/stream")
def stream_clip(job_id: str, clip_id: str) -> FileResponse:
    """Stream a rendered highlight MP4 inline for browser playback."""
    try:
        _, mp4_path, _ = job_manager.get_clip_paths(job_id, clip_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if not mp4_path.is_file():
        raise HTTPException(status_code=404, detail="Clip MP4 file not found.")
    return FileResponse(
        path=mp4_path,
        media_type="video/mp4",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/api/jobs/{job_id}/clips/{clip_id}/download")
def download_clip(job_id: str, clip_id: str) -> FileResponse:
    """Download a rendered highlight clip as an MP4 attachment."""
    try:
        clip, mp4_path, _ = job_manager.get_clip_paths(job_id, clip_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if not mp4_path.is_file():
        raise HTTPException(status_code=404, detail="Clip MP4 file not found.")
    return FileResponse(
        path=mp4_path,
        media_type="video/mp4",
        filename=clip.filename,
        content_disposition_type="attachment",
    )


@app.get("/api/jobs/{job_id}/clips/{clip_id}/thumb")
def get_clip_thumbnail(job_id: str, clip_id: str) -> FileResponse:
    """Serve the JPEG poster frame for a highlight clip."""
    try:
        _, _, thumb_path = job_manager.get_clip_paths(job_id, clip_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if not thumb_path.is_file():
        raise HTTPException(status_code=404, detail="Thumbnail not found.")
    return FileResponse(path=thumb_path, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@app.post("/api/jobs/{job_id}/clips/{clip_id}/trim", response_model=HighlightClip)
def trim_clip(job_id: str, clip_id: str, req: TrimClipRequest) -> HighlightClip:
    """Adjust a highlight clip's start/end times and re-render its MP4 file."""
    try:
        return job_manager.trim_clip(job_id, clip_id, req)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (ValueError, FileNotFoundError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/jobs/{job_id}/clips/custom", response_model=HighlightClip, status_code=201)
def create_custom_clip(job_id: str, req: CustomClipRequest) -> HighlightClip:
    """Create a manual highlight MP4 clip from the fetched source video."""
    try:
        return job_manager.add_custom_clip(job_id, req)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (ValueError, FileNotFoundError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/jobs/{job_id}/download-all")
def download_all_clips(job_id: str) -> FileResponse:
    """Download every highlight MP4 clip for a job bundled as a ZIP archive."""
    try:
        zip_path, zip_name = job_manager.build_zip_bundle(job_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return FileResponse(
        path=zip_path,
        media_type="application/zip",
        filename=zip_name,
        content_disposition_type="attachment",
    )


@app.delete("/api/jobs/{job_id}")
def delete_job(job_id: str) -> dict:
    """Remove a completed/failed job and free its local disk space."""
    try:
        deleted = job_manager.delete_job(job_id)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not deleted:
        raise HTTPException(status_code=404, detail="Job not found.")
    return {"deleted": True, "job_id": job_id}
