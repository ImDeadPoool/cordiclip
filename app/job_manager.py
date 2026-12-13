"""Background job orchestration, disk persistence, and clip editing operations."""

from __future__ import annotations

import shutil
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from app.analyzer import analyze_video_highlights
from app.clipper import build_clips_zip, render_clip_mp4
from app.config import JOBS_DIR, get_settings
from app.downloader import fetch_video, _find_downloaded_source
from app.models import (
    AspectRatioMode,
    CreateJobRequest,
    CustomClipRequest,
    HighlightClip,
    JobRecord,
    TrimClipRequest,
)
from app.utils import slugify_filename, utc_now_iso, validate_video_url


class JobManager:
    """Manages video fetch, highlight review, MP4 cutting, and trim updates."""

    def __init__(self, jobs_root: Path = JOBS_DIR) -> None:
        self.jobs_root = jobs_root
        self.jobs_root.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="cordiclip")
        self._jobs: dict[str, JobRecord] = {}
        self._load_existing_jobs()

    def _job_dir(self, job_id: str) -> Path:
        return self.jobs_root / job_id

    def _job_file(self, job_id: str) -> Path:
        return self._job_dir(job_id) / "job.json"

    def _load_existing_jobs(self) -> None:
        for job_dir in self.jobs_root.iterdir():
            if not job_dir.is_dir():
                continue
            job_file = job_dir / "job.json"
            if not job_file.is_file():
                continue
            try:
                record = JobRecord.model_validate_json(job_file.read_text(encoding="utf-8"))
                # Jobs left mid-run from a previous process exit are marked interrupted/failed
                if record.status in {"queued", "downloading", "analyzing", "clipping"}:
                    record.status = "failed"
                    record.stage_label = "Interrupted"
                    record.error = "Server restarted while this job was running."
                    record.updated_at = utc_now_iso()
                    self._persist_job(record)
                self._jobs[record.job_id] = record
            except Exception:
                continue

    def _persist_job(self, record: JobRecord) -> None:
        job_dir = self._job_dir(record.job_id)
        job_dir.mkdir(parents=True, exist_ok=True)
        job_file = self._job_file(record.job_id)
        tmp_file = job_file.with_suffix(".tmp.json")
        tmp_file.write_text(record.model_dump_json(indent=2), encoding="utf-8")
        tmp_file.replace(job_file)

    def _update_job(self, job_id: str, **changes) -> JobRecord:
        with self._lock:
            record = self._jobs[job_id]
            updated = record.model_copy(update={**changes, "updated_at": utc_now_iso()})
            self._jobs[job_id] = updated
            self._persist_job(updated)
            return updated

    def list_jobs(self) -> list[JobRecord]:
        with self._lock:
            return sorted(self._jobs.values(), key=lambda j: j.created_at, reverse=True)

    def get_job(self, job_id: str) -> JobRecord | None:
        with self._lock:
            return self._jobs.get(job_id)

    def get_source_path(self, job_id: str) -> Path | None:
        job_dir = self._job_dir(job_id)
        if not job_dir.is_dir():
            return None
        return _find_downloaded_source(job_dir)

    def get_clip_paths(self, job_id: str, clip_id: str) -> tuple[HighlightClip, Path, Path]:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                raise KeyError("Job not found.")
            clip = next((c for c in job.clips if c.id == clip_id), None)
            if not clip:
                raise KeyError("Highlight clip not found.")
            job_dir = self._job_dir(job_id)
            return clip, job_dir / "clips" / clip.filename, job_dir / "thumbs" / f"{clip.id}.jpg"

    def create_job(self, req: CreateJobRequest) -> JobRecord:
        clean_url = validate_video_url(req.url)
        if req.min_clip_sec > req.max_clip_sec:
            raise ValueError("Minimum clip duration cannot exceed maximum clip duration.")

        settings = get_settings()
        if not settings.ffmpeg_bin or not settings.ffprobe_bin:
            raise RuntimeError("FFmpeg and FFprobe must be installed to process videos.")

        job_id = uuid.uuid4().hex[:12]
        now = utc_now_iso()
        record = JobRecord(
            job_id=job_id,
            url=clean_url,
            status="queued",
            progress=2,
            stage_label="Queued",
            detail="Preparing video processing pipeline...",
            created_at=now,
            updated_at=now,
            requested_clip_count=req.clip_count,
            min_clip_sec=req.min_clip_sec,
            max_clip_sec=req.max_clip_sec,
            analysis_mode=req.analysis_mode,
            aspect_ratio=req.aspect_ratio,
        )
        with self._lock:
            self._jobs[job_id] = record
            self._persist_job(record)

        # Pass req directly without saving gemini_api_key anywhere on disk
        self._executor.submit(self._run_pipeline, job_id, clean_url, req)
        return record

    def _run_pipeline(self, job_id: str, clean_url: str, req: CreateJobRequest) -> None:
        settings = get_settings()
        job_dir = self._job_dir(job_id)
        clips_dir = job_dir / "clips"
        thumbs_dir = job_dir / "thumbs"

        try:
            self._update_job(
                job_id,
                status="downloading",
                progress=6,
                stage_label="Fetching Video",
                detail="Resolving online video stream...",
            )

            def on_download_progress(pct: int, msg: str) -> None:
                mapped = 6 + int(pct * 0.34)
                self._update_job(
                    job_id,
                    status="downloading",
                    progress=min(40, mapped),
                    stage_label="Fetching Video",
                    detail=msg,
                )

            source_path, metadata, chapters = fetch_video(
                url=clean_url,
                job_dir=job_dir,
                settings=settings,
                on_progress=on_download_progress,
            )

            self._update_job(
                job_id,
                status="analyzing",
                progress=42,
                stage_label="Reviewing Video",
                detail=f"Fetched '{metadata.title}'. Analyzing content for highlight moments...",
                metadata=metadata,
            )

            def on_analysis_progress(pct: int, msg: str) -> None:
                mapped = 42 + int(pct * 0.33)
                self._update_job(
                    job_id,
                    status="analyzing",
                    progress=min(75, mapped),
                    stage_label="Reviewing Video",
                    detail=msg,
                )

            analysis = analyze_video_highlights(
                source_path=source_path,
                job_dir=job_dir,
                metadata=metadata,
                chapters=chapters,
                clip_count=req.clip_count,
                min_clip_sec=req.min_clip_sec,
                max_clip_sec=req.max_clip_sec,
                analysis_mode=req.analysis_mode,
                request_api_key=req.gemini_api_key,
                settings=settings,
                on_progress=on_analysis_progress,
            )

            total = len(analysis.highlights)
            if total == 0:
                raise ValueError("No highlight moments could be extracted from this video.")

            self._update_job(
                job_id,
                status="clipping",
                progress=76,
                stage_label="Cutting MP4 Clips",
                detail=f"Rendering {total} highlight MP4 file{'s' if total != 1 else ''}...",
                engine_used=analysis.engine_used,
                video_summary=analysis.video_summary,
                fallback_note=analysis.fallback_note,
            )

            rendered_clips: list[HighlightClip] = []
            aspect_suffix = "_9x16" if req.aspect_ratio == "portrait_9_16" else ""
            for idx, cand in enumerate(analysis.highlights, start=1):
                clip_id = f"clip_{idx:02d}_{uuid.uuid4().hex[:6]}"
                slug = slugify_filename(cand.title)
                filename = f"highlight_{idx:02d}_{slug}{aspect_suffix}.mp4"
                out_mp4 = clips_dir / filename
                thumb_path = thumbs_dir / f"{clip_id}.jpg"

                self._update_job(
                    job_id,
                    status="clipping",
                    progress=76 + int(((idx - 1) / total) * 22),
                    stage_label="Cutting MP4 Clips",
                    detail=f"Encoding clip {idx}/{total}: {cand.title}...",
                )

                size_bytes = render_clip_mp4(
                    source_path=source_path,
                    out_mp4=out_mp4,
                    thumb_path=thumb_path,
                    start_sec=cand.start_sec,
                    end_sec=cand.end_sec,
                    has_audio=metadata.has_audio,
                    settings=settings,
                    aspect_ratio=req.aspect_ratio,
                    source_height=metadata.height,
                )

                rendered_clips.append(
                    HighlightClip(
                        id=clip_id,
                        index=idx,
                        title=cand.title,
                        reason=cand.reason,
                        category=cand.category,
                        score=cand.score,
                        start_sec=cand.start_sec,
                        end_sec=cand.end_sec,
                        duration_sec=round(cand.end_sec - cand.start_sec, 2),
                        hook_quote=cand.hook_quote,
                        filename=filename,
                        file_size_bytes=size_bytes,
                        version=1,
                        source=cand.source,
                        aspect_ratio=req.aspect_ratio,
                    )
                )

            self._update_job(
                job_id,
                status="completed",
                progress=100,
                stage_label="Ready",
                detail=f"{len(rendered_clips)} MP4 highlight clip{'s' if len(rendered_clips) != 1 else ''} ready to preview & download.",
                clips=rendered_clips,
            )
        except Exception as exc:
            self._update_job(
                job_id,
                status="failed",
                progress=100,
                stage_label="Failed",
                detail="Processing failed.",
                error=str(exc),
            )

    def trim_clip(self, job_id: str, clip_id: str, req: TrimClipRequest) -> HighlightClip:
        """Re-cut an existing highlight MP4 using updated start/end timestamps."""
        settings = get_settings()
        with self._lock:
            job = self._jobs.get(job_id)
            if not job or not job.metadata:
                raise KeyError("Completed video job not found.")
            clip_idx = next((i for i, c in enumerate(job.clips) if c.id == clip_id), None)
            if clip_idx is None:
                raise KeyError("Highlight clip not found.")
            clip = job.clips[clip_idx]
            metadata = job.metadata

        duration = metadata.duration_sec
        start_sec = round(max(0.0, req.start_sec), 2)
        end_sec = round(min(duration, req.end_sec), 2)
        if end_sec <= start_sec + 0.8:
            raise ValueError("Trimmed clip must be at least 0.8 seconds long.")

        source_path = self.get_source_path(job_id)
        if not source_path:
            raise FileNotFoundError("Original fetched video file is no longer available.")

        job_dir = self._job_dir(job_id)
        new_title = req.title.strip() if req.title and req.title.strip() else clip.title
        new_aspect: AspectRatioMode = req.aspect_ratio or clip.aspect_ratio
        aspect_suffix = "_9x16" if new_aspect == "portrait_9_16" else ""
        slug = slugify_filename(new_title)
        new_filename = f"highlight_{clip.index:02d}_{slug}{aspect_suffix}.mp4"
        out_mp4 = job_dir / "clips" / new_filename
        thumb_path = job_dir / "thumbs" / f"{clip.id}.jpg"

        size_bytes = render_clip_mp4(
            source_path=source_path,
            out_mp4=out_mp4,
            thumb_path=thumb_path,
            start_sec=start_sec,
            end_sec=end_sec,
            has_audio=metadata.has_audio,
            settings=settings,
            aspect_ratio=new_aspect,
            source_height=metadata.height,
        )

        # Remove old file if title or format changed filename
        if new_filename != clip.filename:
            old_file = job_dir / "clips" / clip.filename
            if old_file.is_file():
                old_file.unlink()

        with self._lock:
            job = self._jobs[job_id]
            updated_clip = clip.model_copy(
                update={
                    "title": new_title,
                    "start_sec": start_sec,
                    "end_sec": end_sec,
                    "duration_sec": round(end_sec - start_sec, 2),
                    "filename": new_filename,
                    "file_size_bytes": size_bytes,
                    "version": clip.version + 1,
                    "aspect_ratio": new_aspect,
                }
            )
            new_clips = list(job.clips)
            new_clips[clip_idx] = updated_clip
            self._update_job(job_id, clips=new_clips)
            return updated_clip

    def add_custom_clip(self, job_id: str, req: CustomClipRequest) -> HighlightClip:
        """Cut an additional user-defined MP4 highlight clip from the fetched video."""
        settings = get_settings()
        with self._lock:
            job = self._jobs.get(job_id)
            if not job or not job.metadata:
                raise KeyError("Completed video job not found.")
            metadata = job.metadata
            next_index = len(job.clips) + 1

        start_sec = round(max(0.0, req.start_sec), 2)
        end_sec = round(min(metadata.duration_sec, req.end_sec), 2)
        if end_sec <= start_sec + 0.8:
            raise ValueError("Custom clip must be at least 0.8 seconds long.")

        source_path = self.get_source_path(job_id)
        if not source_path:
            raise FileNotFoundError("Original fetched video file is no longer available.")

        job_dir = self._job_dir(job_id)
        clip_id = f"clip_custom_{uuid.uuid4().hex[:6]}"
        aspect_suffix = "_9x16" if req.aspect_ratio == "portrait_9_16" else ""
        slug = slugify_filename(req.title)
        filename = f"highlight_{next_index:02d}_{slug}{aspect_suffix}.mp4"
        out_mp4 = job_dir / "clips" / filename
        thumb_path = job_dir / "thumbs" / f"{clip_id}.jpg"

        size_bytes = render_clip_mp4(
            source_path=source_path,
            out_mp4=out_mp4,
            thumb_path=thumb_path,
            start_sec=start_sec,
            end_sec=end_sec,
            has_audio=metadata.has_audio,
            settings=settings,
            aspect_ratio=req.aspect_ratio,
            source_height=metadata.height,
        )

        new_clip = HighlightClip(
            id=clip_id,
            index=next_index,
            title=req.title.strip(),
            reason="Custom highlight interval selected manually from the reviewed source video.",
            category="Custom Clip",
            score=90,
            start_sec=start_sec,
            end_sec=end_sec,
            duration_sec=round(end_sec - start_sec, 2),
            filename=filename,
            file_size_bytes=size_bytes,
            version=1,
            source="manual",
            aspect_ratio=req.aspect_ratio,
        )

        with self._lock:
            job = self._jobs[job_id]
            self._update_job(job_id, clips=[*job.clips, new_clip])
            return new_clip

    def build_zip_bundle(self, job_id: str) -> tuple[Path, str]:
        """Build a ZIP archive containing all highlight MP4 files for a job."""
        with self._lock:
            job = self._jobs.get(job_id)
            if not job or not job.clips:
                raise KeyError("No highlight clips available for this job.")
            clips = list(job.clips)
            title = job.metadata.title if job.metadata else "highlights"

        job_dir = self._job_dir(job_id)
        zip_name = f"{slugify_filename(title, 40)}_highlights.zip"
        zip_path = job_dir / zip_name
        build_clips_zip(job_dir / "clips", clips, zip_path)
        return zip_path, zip_name

    def delete_job(self, job_id: str) -> bool:
        """Delete a job and its downloaded/clipped media files from disk."""
        with self._lock:
            if job_id not in self._jobs:
                return False
            job = self._jobs[job_id]
            if job.status in {"downloading", "analyzing", "clipping"}:
                raise ValueError("Cannot delete a job while it is actively processing.")
            del self._jobs[job_id]

        job_dir = self._job_dir(job_id)
        if job_dir.exists():
            shutil.rmtree(job_dir, ignore_errors=True)
        return True
