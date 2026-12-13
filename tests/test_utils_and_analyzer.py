"""Unit tests for URL validation, bounds adaptation, and local FFmpeg highlight detection."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from app.analyzer import analyze_with_local_ffmpeg, compute_effective_bounds
from app.config import get_settings
from app.downloader import probe_video
from app.utils import format_timestamp, slugify_filename, validate_video_url


def test_validate_video_url_accepts_http_and_https():
    assert validate_video_url("  https://www.youtube.com/watch?v=dQw4w9WgXcQ ") == (
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    )
    assert validate_video_url("http://127.0.0.1:9000/video.mp4") == "http://127.0.0.1:9000/video.mp4"


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "   ",
        "file:///C:/Windows/win.ini",
        "ftp://example.com/video.mp4",
        "javascript:alert(1)",
        "https://169.254.169.254/latest/meta-data",
    ],
)
def test_validate_video_url_rejects_unsafe_inputs(bad_url: str):
    with pytest.raises(ValueError):
        validate_video_url(bad_url)


def test_slugify_and_timestamp_formatting():
    assert slugify_filename("Epic Reveal!! #1 (2026)") == "epic_reveal_1_2026"
    assert slugify_filename("!!!") == "clip"
    assert format_timestamp(5) == "00:05"
    assert format_timestamp(125.4) == "02:05"
    assert format_timestamp(3661) == "01:01:01"


def test_compute_effective_bounds_adapts_for_short_videos():
    count, eff_min, eff_max = compute_effective_bounds(
        duration_sec=18.0, clip_count=4, min_clip_sec=12.0, max_clip_sec=45.0
    )
    assert count >= 1
    assert eff_min <= eff_max
    assert eff_min <= 12.0


def test_local_ffmpeg_analyzer_detects_audio_and_scene_highlights(tmp_path: Path):
    settings = get_settings()
    assert settings.ffmpeg_bin is not None
    assert settings.ffprobe_bin is not None

    # Generate a 22-second synthetic MP4 with distinct visual scenes and an audio burst around 10-16s
    sample_mp4 = tmp_path / "synthetic_test.mp4"
    cmd = [
        settings.ffmpeg_bin,
        "-y",
        "-v",
        "error",
        "-f",
        "lavfi",
        "-i",
        "testsrc2=size=640x360:rate=24:duration=22",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:sample_rate=44100:duration=22",
        "-af",
        "volume='if(between(t,10,16),1.0,0.08)':eval=frame",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        str(sample_mp4),
    ]
    subprocess.run(cmd, check=True)

    probe = probe_video(sample_mp4, settings)
    assert probe["duration_sec"] == pytest.approx(22.0, abs=0.5)
    assert probe["has_audio"] is True

    from app.models import VideoMetadata

    meta = VideoMetadata(
        title="Synthetic Energy Video",
        source_url="https://example.com/synthetic.mp4",
        extractor="direct",
        **probe,
    )

    result = analyze_with_local_ffmpeg(
        source_path=sample_mp4,
        metadata=meta,
        clip_count=2,
        min_clip_sec=5.0,
        max_clip_sec=9.0,
        settings=settings,
    )

    assert len(result.highlights) >= 1
    assert "Local FFmpeg" in result.engine_used
    for hl in result.highlights:
        assert 0.0 <= hl.start_sec < hl.end_sec <= meta.duration_sec + 0.01
        assert (hl.end_sec - hl.start_sec) >= 4.0

    # At least one highlight should overlap the loud 10-16s burst window
    assert any(min(hl.end_sec, 16.0) - max(hl.start_sec, 10.0) >= 2.0 for hl in result.highlights)


def test_gemini_review_parses_highlights_and_falls_back_in_auto_mode(tmp_path: Path, monkeypatch):
    import types
    import google.genai as genai
    from app.analyzer import _GeminiHighlightItem, _GeminiReviewSchema, analyze_video_highlights
    from app.models import VideoMetadata

    settings = get_settings()
    video_path = tmp_path / "mini.mp4"
    subprocess.run(
        [
            settings.ffmpeg_bin,
            "-y",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc=size=320x180:rate=24:duration=12",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=44100:duration=12",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            str(video_path),
        ],
        check=True,
    )

    meta = VideoMetadata(
        title="Mock Gemini Test",
        source_url="https://example.com/mini.mp4",
        extractor="direct",
        duration_sec=12.0,
        width=320,
        height=180,
        fps=24.0,
        has_audio=True,
        file_size_bytes=video_path.stat().st_size,
    )

    deleted_files: list[str] = []

    class FakeClient:
        def __init__(self, api_key: str):
            self.api_key = api_key
            self.files = types.SimpleNamespace(
                upload=lambda *, file: types.SimpleNamespace(name="files/mock123", state="PROCESSING"),
                get=lambda *, name: types.SimpleNamespace(name=name, state="ACTIVE"),
                delete=lambda *, name: deleted_files.append(name),
            )
            self.models = types.SimpleNamespace(
                generate_content=lambda **kwargs: types.SimpleNamespace(
                    parsed=_GeminiReviewSchema(
                        video_summary="A concise 12s test clip.",
                        highlights=[
                            _GeminiHighlightItem(
                                title="Opening Hook",
                                reason="Strong initial visual demonstration.",
                                category="Key Insight",
                                score=95,
                                start_sec=1.0,
                                end_sec=6.0,
                                hook_quote="Watch this!",
                            )
                        ],
                    )
                )
            )

    monkeypatch.setattr(genai, "Client", FakeClient)

    res = analyze_video_highlights(
        source_path=video_path,
        job_dir=tmp_path,
        metadata=meta,
        chapters=[],
        clip_count=2,
        min_clip_sec=4.0,
        max_clip_sec=8.0,
        analysis_mode="gemini",
        request_api_key="fake-key",
        settings=settings,
    )
    assert res.engine_used.startswith("Gemini AI")
    assert len(res.highlights) == 1
    assert res.highlights[0].title == "Opening Hook"
    assert res.highlights[0].hook_quote == "Watch this!"
    assert deleted_files == ["files/mock123"]

    # Now verify auto mode gracefully falls back to local FFmpeg if Gemini raises an API error
    class FailingClient(FakeClient):
        def __init__(self, api_key: str):
            super().__init__(api_key)
            self.files = types.SimpleNamespace(
                upload=lambda *, file: (_ for _ in ()).throw(RuntimeError("quota exceeded")),
            )

    monkeypatch.setattr(genai, "Client", FailingClient)
    fallback_res = analyze_video_highlights(
        source_path=video_path,
        job_dir=tmp_path,
        metadata=meta,
        chapters=[],
        clip_count=1,
        min_clip_sec=4.0,
        max_clip_sec=8.0,
        analysis_mode="auto",
        request_api_key="fake-key",
        settings=settings,
    )
    assert "Local FFmpeg" in fallback_res.engine_used
    assert fallback_res.fallback_note and "quota exceeded" in fallback_res.fallback_note
    assert len(fallback_res.highlights) >= 1


def test_ytdlp_cookies_decoding_and_friendly_block_message(tmp_path: Path):
    import base64
    from dataclasses import replace
    from app.downloader import _format_ytdlp_error, _prepare_cookies_file

    netscape_text = "# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t0\tPREF\tabc\n"
    encoded = base64.b64encode(netscape_text.encode("utf-8")).decode("ascii")
    settings = replace(get_settings(), ytdlp_cookies_file=None, ytdlp_cookies_content=encoded)

    cookie_path, is_temp = _prepare_cookies_file(tmp_path, settings)
    assert is_temp is True
    assert cookie_path is not None and cookie_path.read_text(encoding="utf-8") == netscape_text

    friendly = _format_ytdlp_error(["ERROR: [youtube] xyz: Failed to extract any player response"], 1)
    assert "YTDLP_COOKIES" in friendly
    assert "cloud hosts" in friendly


