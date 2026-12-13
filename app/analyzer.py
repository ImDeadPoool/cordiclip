"""Hybrid video highlight review: Gemini AI multimodal review + Local FFmpeg fallback."""

from __future__ import annotations

import array
import math
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from pydantic import BaseModel, Field

from app.config import Settings
from app.models import AnalysisMode, ClipSource, VideoMetadata
from app.utils import format_timestamp, run_command_checked, subprocess_kwargs

SILENCE_START_RE = re.compile(r"silence_start:\s*([0-9.]+)")
SILENCE_END_RE = re.compile(r"silence_end:\s*([0-9.]+)")
PTS_TIME_RE = re.compile(r"pts_time:([0-9.]+)")

ProgressCallback = Callable[[int, str], None]


@dataclass
class HighlightCandidate:
    """Proposed highlight window prior to rendering to MP4."""

    title: str
    reason: str
    category: str
    score: int
    start_sec: float
    end_sec: float
    hook_quote: str | None = None
    source: ClipSource = "local"


@dataclass
class AnalysisResult:
    """Complete highlight analysis result from either Gemini AI or Local FFmpeg."""

    highlights: list[HighlightCandidate]
    engine_used: str
    video_summary: str
    fallback_note: str | None = None


class _GeminiHighlightItem(BaseModel):
    title: str = Field(..., description="Short punchy title for this highlight clip (3-8 words)")
    reason: str = Field(..., description="Why this moment stands out after reviewing video and audio")
    category: str = Field(..., description="One of: Key Insight, High Energy, Demo, Story, Reaction, Takeaway")
    score: int = Field(..., ge=1, le=100, description="Highlight importance score 1-100")
    start_sec: float = Field(..., ge=0.0, description="Clip start time in seconds")
    end_sec: float = Field(..., gt=0.0, description="Clip end time in seconds")
    hook_quote: str | None = Field(default=None, description="Brief spoken quote or visual hook if applicable")


class _GeminiReviewSchema(BaseModel):
    video_summary: str = Field(..., description="2-3 sentence overview of what the video covers")
    highlights: list[_GeminiHighlightItem]


def compute_effective_bounds(
    duration_sec: float,
    clip_count: int,
    min_clip_sec: float,
    max_clip_sec: float,
) -> tuple[int, float, float]:
    """Adapt requested clip count and duration range so short videos always yield valid clips."""
    if duration_sec <= 6.0:
        return 1, max(1.0, duration_sec), duration_sec

    eff_min = min(min_clip_sec, max(3.0, duration_sec / max(1.0, clip_count * 1.4)))
    eff_max = min(max_clip_sec, max(eff_min + 2.0, duration_sec * 0.78))
    if eff_max < eff_min:
        eff_max = eff_min

    max_fit = max(1, int(duration_sec // max(3.0, eff_min)))
    eff_count = min(clip_count, max_fit)
    return eff_count, round(eff_min, 2), round(eff_max, 2)


def _normalize_candidates(
    candidates: list[HighlightCandidate],
    duration_sec: float,
    max_count: int,
    min_len: float,
    max_len: float,
) -> list[HighlightCandidate]:
    """Clamp timestamps, remove overlapping intervals, and return chronologically ordered highlights."""
    cleaned: list[HighlightCandidate] = []
    for item in candidates:
        start = max(0.0, min(item.start_sec, max(0.0, duration_sec - 1.5)))
        end = min(duration_sec, item.end_sec)
        if end <= start + 1.5:
            continue

        span = end - start
        if span > max_len:
            end = min(duration_sec, start + max_len)
        elif span < min_len and duration_sec >= min_len:
            need = min_len - span
            start = max(0.0, start - need * 0.35)
            end = min(duration_sec, start + min_len)
            if end - start < min_len:
                start = max(0.0, end - min_len)

        cleaned.append(
            HighlightCandidate(
                title=item.title.strip()[:90] or "Highlight Moment",
                reason=item.reason.strip()[:260] or "Standout video moment",
                category=item.category.strip()[:32] or "Highlight",
                score=max(1, min(100, int(item.score))),
                start_sec=round(start, 2),
                end_sec=round(end, 2),
                hook_quote=item.hook_quote.strip()[:180] if item.hook_quote else None,
                source=item.source,
            )
        )

    # Greedily keep highest-scoring non-overlapping clips
    ranked = sorted(cleaned, key=lambda c: c.score, reverse=True)
    accepted: list[HighlightCandidate] = []
    for cand in ranked:
        overlaps = any(
            min(cand.end_sec, ex.end_sec) - max(cand.start_sec, ex.start_sec) > 2.0
            for ex in accepted
        )
        if not overlaps:
            accepted.append(cand)
        if len(accepted) >= max_count:
            break

    accepted.sort(key=lambda c: c.start_sec)
    return accepted


def _prepare_gemini_proxy(source_path: Path, job_dir: Path, metadata: VideoMetadata, settings: Settings) -> tuple[Path, bool]:
    """Create a compact MP4 proxy for fast Gemini Files API upload when the source is large."""
    if not settings.ffmpeg_bin:
        return source_path, False

    size_mb = source_path.stat().st_size / (1024 * 1024)
    if size_mb <= 35.0 and source_path.suffix.lower() == ".mp4":
        return source_path, False

    proxy_path = job_dir / "analysis_proxy.mp4"
    cmd = [
        settings.ffmpeg_bin,
        "-y",
        "-v",
        "error",
        "-i",
        str(source_path),
        "-vf",
        "scale='min(640,iw)':-2",
        "-r",
        "3",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "32",
        "-pix_fmt",
        "yuv420p",
    ]
    if metadata.has_audio:
        cmd.extend(["-c:a", "aac", "-b:a", "64k", "-ac", "1"])
    else:
        cmd.append("-an")
    cmd.extend(["-movflags", "+faststart", str(proxy_path)])

    run_command_checked(cmd, timeout=300, error_prefix="Failed to prepare video proxy for AI review")
    return proxy_path, True


def _file_state_name(file_obj) -> str:
    """Safely normalize Gemini File state enum/string into uppercase string."""
    state = getattr(file_obj, "state", "")
    if hasattr(state, "name"):
        return str(state.name).upper()
    return str(state).split(".")[-1].upper()


def analyze_with_gemini(
    source_path: Path,
    job_dir: Path,
    metadata: VideoMetadata,
    chapters: list[dict],
    clip_count: int,
    min_clip_sec: float,
    max_clip_sec: float,
    api_key: str,
    settings: Settings,
    on_progress: ProgressCallback | None = None,
) -> AnalysisResult:
    """Upload the video (or lightweight proxy) to Gemini and review it for highlight moments."""
    from google import genai
    from google.genai import types

    eff_count, eff_min, eff_max = compute_effective_bounds(
        metadata.duration_sec, clip_count, min_clip_sec, max_clip_sec
    )

    if on_progress:
        on_progress(15, "Preparing video for Gemini multimodal review...")
    upload_path, created_proxy = _prepare_gemini_proxy(source_path, job_dir, metadata, settings)

    client = genai.Client(api_key=api_key)
    uploaded_file = None

    try:
        if on_progress:
            on_progress(35, "Uploading video to Gemini for visual & audio review...")
        uploaded_file = client.files.upload(file=str(upload_path))

        wait_start = time.monotonic()
        while _file_state_name(uploaded_file) in {"PROCESSING", ""}:
            if time.monotonic() - wait_start > 240:
                raise TimeoutError("Gemini video processing timed out.")
            if on_progress:
                on_progress(52, "Gemini is processing video frames & audio...")
            time.sleep(3)
            uploaded_file = client.files.get(name=uploaded_file.name)

        if _file_state_name(uploaded_file) == "FAILED":
            raise RuntimeError("Gemini could not process the uploaded video stream.")

        if on_progress:
            on_progress(72, "Gemini is reviewing video to pick highlight moments...")

        chapter_hint = ""
        if chapters:
            formatted = [
                f"- {format_timestamp(c.get('start_time', 0))}: {c.get('title', 'Chapter')}"
                for c in chapters[:20]
            ]
            chapter_hint = "\nKnown video chapters:\n" + "\n".join(formatted)

        prompt = (
            f"You are an expert video editor reviewing the video '{metadata.title}' "
            f"(exact total duration: {metadata.duration_sec:.2f} seconds).\n"
            "Watch the visuals and listen to the audio/speech carefully across the full timeline.\n"
            f"Identify up to {eff_count} of the strongest, self-contained highlight moments suitable as standalone MP4 clips.\n"
            f"Constraints:\n"
            f"- Each clip MUST be between {eff_min:.1f} and {eff_max:.1f} seconds long (unless total video is shorter).\n"
            f"- All start_sec and end_sec values MUST satisfy 0 <= start_sec < end_sec <= {metadata.duration_sec:.2f}.\n"
            "- Clips must NOT overlap with each other.\n"
            "- Start slightly before the hook/action and end after the payoff or sentence finishes cleanly.\n"
            "- Avoid generic intro/outro filler unless genuinely remarkable.\n"
            f"{chapter_hint}"
        )

        response = client.models.generate_content(
            model=settings.gemini_model,
            contents=[uploaded_file, prompt],
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=_GeminiReviewSchema,
                temperature=0.3,
            ),
        )

        parsed = getattr(response, "parsed", None)
        if parsed is None:
            parsed = _GeminiReviewSchema.model_validate_json(response.text)

        raw_candidates = [
            HighlightCandidate(
                title=h.title,
                reason=h.reason,
                category=h.category,
                score=h.score,
                start_sec=h.start_sec,
                end_sec=h.end_sec,
                hook_quote=h.hook_quote,
                source="gemini",
            )
            for h in parsed.highlights
        ]
        normalized = _normalize_candidates(
            raw_candidates, metadata.duration_sec, eff_count, eff_min, eff_max
        )
        if not normalized:
            raise ValueError("Gemini returned no valid highlight intervals.")

        if on_progress:
            on_progress(95, f"Gemini selected {len(normalized)} highlight moments.")

        return AnalysisResult(
            highlights=normalized,
            engine_used=f"Gemini AI ({settings.gemini_model})",
            video_summary=parsed.video_summary.strip(),
        )
    finally:
        if uploaded_file is not None:
            try:
                client.files.delete(name=uploaded_file.name)
            except Exception:
                pass
        if created_proxy and upload_path.exists():
            try:
                upload_path.unlink()
            except Exception:
                pass


def _extract_audio_energy(source_path: Path, duration_sec: float, ffmpeg_bin: str) -> list[float]:
    """Compute per-second normalized RMS audio energy directly from 8kHz mono PCM."""
    n_bins = max(1, int(math.ceil(duration_sec)))
    sample_rate = 8000
    bytes_per_sec = sample_rate * 2

    proc = subprocess.Popen(
        [
            ffmpeg_bin,
            "-v",
            "error",
            "-i",
            str(source_path),
            "-vn",
            "-ac",
            "1",
            "-ar",
            str(sample_rate),
            "-f",
            "s16le",
            "-",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        **subprocess_kwargs(),
    )

    rms_values: list[float] = []
    assert proc.stdout is not None
    try:
        while len(rms_values) < n_bins:
            chunk = proc.stdout.read(bytes_per_sec)
            if not chunk:
                break
            even_len = len(chunk) - (len(chunk) % 2)
            if even_len <= 0:
                rms_values.append(0.0)
                continue
            samples = array.array("h")
            samples.frombytes(chunk[:even_len])
            sq_sum = sum(s * s for s in samples)
            rms = math.sqrt(sq_sum / len(samples)) / 32768.0
            rms_values.append(rms)
    finally:
        proc.stdout.close()
        if proc.stderr:
            proc.stderr.close()
        proc.wait(timeout=180)

    while len(rms_values) < n_bins:
        rms_values.append(0.0)

    max_rms = max(rms_values) if rms_values else 0.0
    if max_rms <= 1e-6:
        return [0.0] * n_bins

    # Combine normalized amplitude with local positive excitement bursts
    scores: list[float] = []
    for i, val in enumerate(rms_values):
        prev_window = rms_values[max(0, i - 4) : i]
        baseline = sum(prev_window) / len(prev_window) if prev_window else val
        burst = max(0.0, val - baseline)
        combined = 0.65 * (val / max_rms) + 0.35 * min(1.0, burst / (max_rms * 0.5 + 1e-6))
        scores.append(min(1.0, combined))
    return scores


def _detect_silence_gaps(source_path: Path, ffmpeg_bin: str) -> list[tuple[float, float]]:
    """Detect natural pause/silence spans in the audio stream for clean clip boundaries."""
    proc = subprocess.run(
        [
            ffmpeg_bin,
            "-v",
            "info",
            "-i",
            str(source_path),
            "-af",
            "silencedetect=noise=-30dB:d=0.4",
            "-vn",
            "-f",
            "null",
            "-",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
        **subprocess_kwargs(),
    )
    gaps: list[tuple[float, float]] = []
    cur_start: float | None = None
    for line in (proc.stderr or "").splitlines():
        m_start = SILENCE_START_RE.search(line)
        if m_start:
            cur_start = float(m_start.group(1))
        m_end = SILENCE_END_RE.search(line)
        if m_end and cur_start is not None:
            gaps.append((cur_start, float(m_end.group(1))))
            cur_start = None
    return gaps


def _detect_scene_cuts(source_path: Path, ffmpeg_bin: str) -> list[float]:
    """Sample frames at 4fps and return timestamps of notable visual scene changes."""
    proc = subprocess.run(
        [
            ffmpeg_bin,
            "-v",
            "info",
            "-i",
            str(source_path),
            "-vf",
            "fps=4,select='gt(scene,0.22)',showinfo",
            "-an",
            "-f",
            "null",
            "-",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=240,
        **subprocess_kwargs(),
    )
    cuts: list[float] = []
    for line in (proc.stderr or "").splitlines():
        if "showinfo" in line:
            match = PTS_TIME_RE.search(line)
            if match:
                cuts.append(round(float(match.group(1)), 2))
    return cuts


def _snap_boundary(
    target: float,
    silence_points: list[float],
    scene_cuts: list[float],
    min_bound: float,
    max_bound: float,
) -> float:
    """Snap a clip boundary to a nearby natural audio pause or scene cut within +/-2.5s."""
    best = target
    best_dist = 2.5
    for pt in silence_points:
        if min_bound <= pt <= max_bound:
            dist = abs(pt - target)
            if dist < best_dist:
                best_dist = dist
                best = pt
    if best != target:
        return round(best, 2)

    best_cut_dist = 1.8
    for cut in scene_cuts:
        if min_bound <= cut <= max_bound:
            dist = abs(cut - target)
            if dist < best_cut_dist:
                best_cut_dist = dist
                best = cut
    return round(best, 2)


def analyze_with_local_ffmpeg(
    source_path: Path,
    metadata: VideoMetadata,
    clip_count: int,
    min_clip_sec: float,
    max_clip_sec: float,
    settings: Settings,
    on_progress: ProgressCallback | None = None,
    fallback_note: str | None = None,
) -> AnalysisResult:
    """Analyze audio energy, natural speech pauses, and visual scene changes locally via FFmpeg."""
    if not settings.ffmpeg_bin:
        raise RuntimeError("FFmpeg is required for local video highlight analysis.")

    duration = metadata.duration_sec
    eff_count, eff_min, eff_max = compute_effective_bounds(
        duration, clip_count, min_clip_sec, max_clip_sec
    )
    n_bins = max(1, int(math.ceil(duration)))

    if duration <= eff_min + 1.0:
        single = [
            HighlightCandidate(
                title=f"{metadata.title[:50]} — Full Highlight",
                reason="Short video preserved cleanly as a single full-length MP4 highlight.",
                category="Full Moment",
                score=92,
                start_sec=0.0,
                end_sec=round(duration, 2),
                source="local",
            )
        ]
        return AnalysisResult(
            highlights=single,
            engine_used="Local FFmpeg Analyzer (Audio + Scene Dynamics)",
            video_summary=f"Analyzed {metadata.title} ({format_timestamp(duration)}). Preserved the full segment as a single highlight clip.",
            fallback_note=fallback_note,
        )

    audio_scores = [0.0] * n_bins
    silence_gaps: list[tuple[float, float]] = []
    if metadata.has_audio:
        if on_progress:
            on_progress(25, "Scanning audio energy spikes and vocal peaks...")
        audio_scores = _extract_audio_energy(source_path, duration, settings.ffmpeg_bin)
        if on_progress:
            on_progress(48, "Detecting speech pauses for clean clip boundaries...")
        silence_gaps = _detect_silence_gaps(source_path, settings.ffmpeg_bin)

    if on_progress:
        on_progress(70, "Scanning visual scene transitions and motion cuts...")
    scene_cuts = _detect_scene_cuts(source_path, settings.ffmpeg_bin)

    # Convert scene cut timestamps into smoothed per-second transition density
    scene_scores = [0.0] * n_bins
    for cut in scene_cuts:
        idx = min(n_bins - 1, max(0, int(cut)))
        for offset, weight in ((-2, 0.35), (-1, 0.65), (0, 1.0), (1, 0.65), (2, 0.35)):
            pos = idx + offset
            if 0 <= pos < n_bins:
                scene_scores[pos] += weight
    max_scene = max(scene_scores) if scene_scores else 0.0
    if max_scene > 0:
        scene_scores = [min(1.0, s / max_scene) for s in scene_scores]

    # Combine audio + visual scores into a single interest curve
    combined: list[float] = []
    for t in range(n_bins):
        if metadata.has_audio and any(audio_scores):
            val = 0.65 * audio_scores[t] + 0.35 * scene_scores[t]
        elif max_scene > 0:
            val = scene_scores[t]
        else:
            # Gentle midpoint bias if video is completely silent and static
            rel = (t + 0.5) / n_bins
            val = 0.5 + 0.35 * math.sin(rel * math.pi)
        # Mildly damp extreme intro/outro edges on longer videos
        if duration > 45.0 and (t < duration * 0.03 or t > duration * 0.96):
            val *= 0.65
        combined.append(val)

    avg_combined = sum(combined) / len(combined) if combined else 0.5
    silence_starts = [g[0] for g in silence_gaps]
    silence_ends = [g[1] for g in silence_gaps]

    # Score sliding windows of target midpoint length and extract non-overlapping peaks
    target_len = max(eff_min, min(eff_max, round((eff_min + eff_max) * 0.5, 1)))
    win_bins = max(3, int(round(target_len)))
    win_bins = min(win_bins, n_bins)

    window_entries: list[tuple[float, int, int]] = []
    for start_idx in range(0, max(1, n_bins - win_bins + 1)):
        end_idx = min(n_bins, start_idx + win_bins)
        seg = combined[start_idx:end_idx]
        mean_val = sum(seg) / len(seg)
        peak_val = max(seg)
        score_raw = 0.65 * mean_val + 0.35 * peak_val
        window_entries.append((score_raw, start_idx, end_idx))

    window_entries.sort(key=lambda item: item[0], reverse=True)

    chosen: list[tuple[float, int, int]] = []
    for entry in window_entries:
        _, s_idx, e_idx = entry
        if any(min(e_idx, ce) - max(s_idx, cs) > 2 for _, cs, ce in chosen):
            continue
        chosen.append(entry)
        if len(chosen) >= eff_count:
            break

    # If remaining timeline gaps exist and user asked for more clips, ensure coverage
    chosen.sort(key=lambda item: item[1])
    top_raw = max((c[0] for c in chosen), default=1.0) or 1.0

    candidates: list[HighlightCandidate] = []
    for idx, (raw_score, s_idx, e_idx) in enumerate(chosen, start=1):
        raw_start = float(s_idx)
        raw_end = min(duration, float(e_idx))

        snapped_start = _snap_boundary(
            raw_start, silence_ends, scene_cuts, max(0.0, raw_start - 2.5), min(raw_end - eff_min, raw_start + 2.5)
        )
        snapped_end = _snap_boundary(
            raw_end, silence_starts, scene_cuts, max(snapped_start + eff_min, raw_end - 2.5), min(duration, raw_end + 2.5)
        )
        if snapped_end - snapped_start > eff_max:
            snapped_end = min(duration, snapped_start + eff_max)

        seg_audio = audio_scores[s_idx:e_idx]
        seg_scene_count = sum(1 for c in scene_cuts if snapped_start <= c <= snapped_end)
        audio_peak = max(seg_audio) if seg_audio else 0.0
        rel_lift = int(round(((sum(combined[s_idx:e_idx]) / max(1, e_idx - s_idx)) / max(0.05, avg_combined) - 1.0) * 100))

        if audio_peak > 0.72 and seg_scene_count >= 2:
            category = "Peak Moment"
            title = f"Peak Energy & Action #{idx}"
        elif audio_peak > 0.65:
            category = "High Energy"
            title = f"Vocal / Audio Highlight #{idx}"
        elif seg_scene_count >= 3:
            category = "Dynamic Sequence"
            title = f"Key Visual Sequence #{idx}"
        else:
            category = "Key Segment"
            title = f"Highlight Moment #{idx}"

        reasons: list[str] = []
        if metadata.has_audio and any(audio_scores):
            reasons.append(f"audio intensity {max(0, rel_lift):+d}% vs video average" if rel_lift > 5 else "sustained speech/audio activity")
        if seg_scene_count > 0:
            reasons.append(f"{seg_scene_count} visual scene transition{'s' if seg_scene_count != 1 else ''}")
        if silence_gaps:
            reasons.append("trimmed to natural pauses")
        reason_text = "Selected from " + ", ".join(reasons) + "." if reasons else "Balanced segment across timeline."

        norm_score = max(68, min(98, int(round(68 + 30 * (raw_score / top_raw)))))
        candidates.append(
            HighlightCandidate(
                title=title,
                reason=reason_text[0].upper() + reason_text[1:],
                category=category,
                score=norm_score,
                start_sec=round(snapped_start, 2),
                end_sec=round(snapped_end, 2),
                source="local",
            )
        )

    final_highlights = _normalize_candidates(candidates, duration, eff_count, eff_min, eff_max)
    if on_progress:
        on_progress(95, f"Identified {len(final_highlights)} highlight moments locally.")

    summary = (
        f"Reviewed {format_timestamp(duration)} of '{metadata.title}' using audio energy dynamics"
        f"{f' and {len(scene_cuts)} visual scene cuts' if scene_cuts else ''}; "
        f"extracted the top {len(final_highlights)} standalone highlight clips."
    )

    return AnalysisResult(
        highlights=final_highlights,
        engine_used="Local FFmpeg Analyzer (Audio + Scene Dynamics)",
        video_summary=summary,
        fallback_note=fallback_note,
    )


def analyze_video_highlights(
    source_path: Path,
    job_dir: Path,
    metadata: VideoMetadata,
    chapters: list[dict],
    clip_count: int,
    min_clip_sec: float,
    max_clip_sec: float,
    analysis_mode: AnalysisMode,
    request_api_key: str | None,
    settings: Settings,
    on_progress: ProgressCallback | None = None,
) -> AnalysisResult:
    """Select Gemini AI or Local FFmpeg analysis according to mode and API key availability."""
    api_key = (request_api_key or "").strip() or settings.gemini_api_key

    if analysis_mode == "gemini":
        if not api_key:
            raise ValueError(
                "Gemini AI mode was selected, but no Gemini API key is configured. "
                "Add one in Settings or switch to Auto / Local FFmpeg mode."
            )
        return analyze_with_gemini(
            source_path=source_path,
            job_dir=job_dir,
            metadata=metadata,
            chapters=chapters,
            clip_count=clip_count,
            min_clip_sec=min_clip_sec,
            max_clip_sec=max_clip_sec,
            api_key=api_key,
            settings=settings,
            on_progress=on_progress,
        )

    if analysis_mode == "auto" and api_key:
        try:
            return analyze_with_gemini(
                source_path=source_path,
                job_dir=job_dir,
                metadata=metadata,
                chapters=chapters,
                clip_count=clip_count,
                min_clip_sec=min_clip_sec,
                max_clip_sec=max_clip_sec,
                api_key=api_key,
                settings=settings,
                on_progress=on_progress,
            )
        except Exception as exc:
            return analyze_with_local_ffmpeg(
                source_path=source_path,
                metadata=metadata,
                clip_count=clip_count,
                min_clip_sec=min_clip_sec,
                max_clip_sec=max_clip_sec,
                settings=settings,
                on_progress=on_progress,
                fallback_note=f"Gemini review fell back to Local FFmpeg Analyzer ({exc}).",
            )

    note = None
    if analysis_mode == "auto" and not api_key:
        note = "Running Local FFmpeg Analyzer (add a Gemini API key in Settings for multimodal AI review)."

    return analyze_with_local_ffmpeg(
        source_path=source_path,
        metadata=metadata,
        clip_count=clip_count,
        min_clip_sec=min_clip_sec,
        max_clip_sec=max_clip_sec,
        settings=settings,
        on_progress=on_progress,
        fallback_note=note,
    )
