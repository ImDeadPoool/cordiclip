"""End-to-end API tests: fetch HTTP MP4 -> review -> render MP4 clips -> trim -> custom clip -> ZIP."""

from __future__ import annotations

import functools
import http.server
import io
import socketserver
import subprocess
import threading
import time
import zipfile
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import get_settings
from app.downloader import probe_video
from app.job_manager import JobManager
from app import main as app_main


def _make_sample_video(dest: Path, duration_sec: int = 18) -> None:
    settings = get_settings()
    assert settings.ffmpeg_bin is not None
    # Two alternating color/test segments so scene detector also sees a clear cut at 9s
    cmd = [
        settings.ffmpeg_bin,
        "-y",
        "-v",
        "error",
        "-f",
        "lavfi",
        "-i",
        f"testsrc=size=640x360:rate=24:duration={duration_sec // 2}",
        "-f",
        "lavfi",
        "-i",
        f"smptebars=size=640x360:rate=24:duration={duration_sec - duration_sec // 2}",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency=523:sample_rate=44100:duration={duration_sec}",
        "-filter_complex",
        "[0:v][1:v]concat=n=2:v=1:a=0[v];[2:a]volume='if(between(t,7,14),1.0,0.12)':eval=frame[a]",
        "-map",
        "[v]",
        "-map",
        "[a]",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        str(dest),
    ]
    subprocess.run(cmd, check=True)


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format, *args):  # noqa: A002
        return


def test_full_video_fetch_analyze_clip_trim_and_download(tmp_path: Path, monkeypatch):
    # Isolate job storage in tmp_path
    test_jobs_dir = tmp_path / "jobs"
    monkeypatch.setattr(app_main, "job_manager", JobManager(jobs_root=test_jobs_dir))

    # Host a real generated MP4 on an ephemeral local HTTP server
    media_dir = tmp_path / "media"
    media_dir.mkdir()
    sample_file = media_dir / "demo_talk.mp4"
    _make_sample_video(sample_file, duration_sec=18)

    handler = functools.partial(_QuietHandler, directory=str(media_dir))
    with socketserver.TCPServer(("127.0.0.1", 0), handler) as httpd:
        port = httpd.server_address[1]
        server_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        server_thread.start()
        try:
            client = TestClient(app_main.app)

            # 0. Health check
            health_res = client.get("/health")
            assert health_res.status_code == 200
            assert health_res.json() == {"status": "ok"}

            # 1. Capabilities check
            cap_res = client.get("/api/capabilities")
            assert cap_res.status_code == 200
            caps = cap_res.json()
            assert caps["ffmpeg_ready"] is True
            assert caps["ffprobe_ready"] is True
            assert caps["ytdlp_ready"] is True

            # 2. Submit online video URL
            create_res = client.post(
                "/api/jobs",
                json={
                    "url": f"http://127.0.0.1:{port}/demo_talk.mp4",
                    "clip_count": 2,
                    "min_clip_sec": 4.0,
                    "max_clip_sec": 9.0,
                    "analysis_mode": "local",
                },
            )
            assert create_res.status_code == 201
            job_id = create_res.json()["job_id"]

            # 3. Poll until job completes
            deadline = time.monotonic() + 60.0
            job_data = None
            while time.monotonic() < deadline:
                poll_res = client.get(f"/api/jobs/{job_id}")
                assert poll_res.status_code == 200
                job_data = poll_res.json()
                if job_data["status"] in {"completed", "failed"}:
                    break
                time.sleep(0.4)

            assert job_data is not None
            assert job_data["status"] == "completed", f"Job failed: {job_data.get('error')}"
            assert job_data["metadata"]["extractor"] == "direct"
            assert len(job_data["clips"]) >= 1

            first_clip = job_data["clips"][0]
            clip_id = first_clip["id"]

            # 4. Stream & download rendered MP4 clip and verify with ffprobe
            dl_res = client.get(f"/api/jobs/{job_id}/clips/{clip_id}/download")
            assert dl_res.status_code == 200
            assert "attachment" in dl_res.headers.get("content-disposition", "").lower()
            assert dl_res.headers.get("content-type", "").startswith("video/mp4")

            downloaded_mp4 = tmp_path / "downloaded_clip.mp4"
            downloaded_mp4.write_bytes(dl_res.content)
            clip_probe = probe_video(downloaded_mp4, get_settings())
            assert clip_probe["duration_sec"] >= 2.0
            assert clip_probe["width"] == 640
            assert clip_probe["height"] == 360

            # Thumbnail check
            thumb_res = client.get(f"/api/jobs/{job_id}/clips/{clip_id}/thumb")
            assert thumb_res.status_code == 200
            assert thumb_res.content[:3] == b"\xff\xd8\xff"

            # 5. Trim clip & verify new MP4 duration updates
            trim_res = client.post(
                f"/api/jobs/{job_id}/clips/{clip_id}/trim",
                json={"start_sec": 2.0, "end_sec": 7.5},
            )
            assert trim_res.status_code == 200
            trimmed = trim_res.json()
            assert trimmed["version"] == 2
            assert trimmed["duration_sec"] == 5.5

            trimmed_dl = client.get(f"/api/jobs/{job_id}/clips/{clip_id}/download")
            trimmed_mp4 = tmp_path / "trimmed_clip.mp4"
            trimmed_mp4.write_bytes(trimmed_dl.content)
            trimmed_probe = probe_video(trimmed_mp4, get_settings())
            assert 5.0 <= trimmed_probe["duration_sec"] <= 6.2

            # 6. Create custom clip
            custom_res = client.post(
                f"/api/jobs/{job_id}/clips/custom",
                json={"title": "Manual Cut", "start_sec": 10.0, "end_sec": 15.0},
            )
            assert custom_res.status_code == 201
            assert custom_res.json()["source"] == "manual"

            # 7. Download all as ZIP
            zip_res = client.get(f"/api/jobs/{job_id}/download-all")
            assert zip_res.status_code == 200
            with zipfile.ZipFile(io.BytesIO(zip_res.content), "r") as zf:
                names = zf.namelist()
                assert len(names) >= 2
                assert all(name.endswith(".mp4") for name in names)

            # 8. Delete job cleanup
            del_res = client.delete(f"/api/jobs/{job_id}")
            assert del_res.status_code == 200
            assert client.get(f"/api/jobs/{job_id}").status_code == 404
        finally:
            httpd.shutdown()
