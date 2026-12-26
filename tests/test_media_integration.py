from contextlib import contextmanager
from http.client import IncompleteRead
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
from pathlib import Path
import shutil
import os
import subprocess
import threading
import time
from unittest.mock import Mock
from urllib.error import URLError

import pytest

from local_agent import server
from video_downloader import core, resolver
from video_downloader.worker import run_download_worker
from video_downloader import worker


@pytest.fixture
def sample_video(tmp_path):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not shutil.which("ffprobe"):
        pytest.skip("Local FFmpeg/ffprobe required for media integration tests")
    path = tmp_path / "fixture.mp4"
    subprocess.run([ffmpeg, "-v", "error", "-f", "lavfi", "-i", "color=c=green:s=64x64:r=10",
                    "-f", "lavfi", "-i", "sine=frequency=440", "-t", "1", "-c:v", "libx264",
                    "-pix_fmt", "yuv420p", "-c:a", "aac", "-movflags", "+faststart", str(path)],
                   check=True, capture_output=True, timeout=20)
    return path


@contextmanager
def media_server(body, *, slow=False, declared_length=None):
    requested = threading.Event()
    release = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(len(body) if declared_length is None else declared_length))
            self.end_headers()
            requested.set()
            if slow:
                release.wait(10)
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def log_message(self, *args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_port}/fixture.mp4", requested
    finally:
        release.set()
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=3)


def resolved_media(url):
    info = core.make_direct_video_info(url=url, webpage_url=url, title="Fixture")
    return resolver.ResolvedVideo(info=info, source="douyin-share")


def test_worker_downloads_real_local_media(sample_video, tmp_path):
    with media_server(sample_video.read_bytes()) as (url, requested):
        result = run_download_worker(resolved_media(url), None, tmp_path / "download", lambda x: None, lambda x: None, lambda: None)
    assert requested.is_set()
    assert len(result.files) == 1
    assert result.files[0].read_bytes() == sample_video.read_bytes()
    assert result.video_resolution == "64x64"
    core.validate_media_file(result.files[0], "video")


def test_douyin_finished_task_displays_measured_resolution(tmp_path, monkeypatch):
    task = server.AgentTask(id="douyin", text="fixture", resolved=resolved_media("https://example.test/clip.mp4"))
    monkeypatch.setitem(server.state.tasks, task.id, task)
    monkeypatch.setattr(server.state.settings, "download_dir", tmp_path)
    result = core.DownloadResult(tmp_path, [tmp_path / "clip.mp4"], video_resolution="720x1280")
    monkeypatch.setattr(server, "run_download_worker", lambda **kwargs: result)
    server.run_download_task(task.id, None)
    assert task.status == "completed"
    assert server.task_payload(task)["info"]["formats"][0]["resolution"] == "720x1280"


def test_direct_download_rejects_real_truncated_playback(sample_video, tmp_path):
    output = tmp_path / "download"
    with media_server(sample_video.read_bytes()) as (url, requested):
        info = core.make_direct_video_info(url=url, webpage_url=url, title="Fixture", duration=47)
        with pytest.raises(core.VideoDownloaderError) as error:
            core.download_direct_video(info, output)
    assert requested.is_set()
    assert error.value.code == "invalid_media"
    assert not list(output.iterdir())


def test_image_short_read_uses_backup_and_discards_partial(tmp_path):
    png = (Path(__file__).resolve().parents[1] / "web/apple-touch-icon.png").read_bytes()
    with media_server(png[:128], declared_length=len(png)) as (first, requested), media_server(png) as (backup, retried):
        image = core.ImageItem(url=first, ext="png", alternative_urls=[backup])
        info = core.make_image_info(url=first, webpage_url=first, title="Fixture", images=[image])
        result = core.download_images(info, tmp_path)
    assert requested.is_set() and retried.is_set()
    assert len(result.files) == 1 and result.files[0].read_bytes() == png
    assert not list(tmp_path.rglob("*.part"))


def test_image_without_declared_length_still_needs_complete_png(tmp_path):
    image = tmp_path / "image.part"
    image.write_bytes((Path(__file__).resolve().parents[1] / "web/apple-touch-icon.png").read_bytes()[:128])
    with pytest.raises(core.VideoDownloaderError) as error:
        core.validate_media_file(image, "image")
    assert error.value.code == "invalid_media"


def test_direct_short_read_tries_alternative_even_if_playable(sample_video, tmp_path):
    body = sample_video.read_bytes()
    output = tmp_path / "download"
    with media_server(body, declared_length=len(body) + 1) as (first, requested), media_server(body) as (backup, retried):
        info = core.make_direct_video_info(url=first, webpage_url=first, title="Fixture", alternative_video_urls=[backup])
        result = core.download_direct_video(info, output)
    assert requested.is_set() and retried.is_set()
    assert list(output.iterdir()) == result.files
    assert result.files[0].read_bytes() == body


@pytest.mark.parametrize("length", [0, 2, 20, "invalid", None])
def test_direct_file_checks_declared_bytes_but_allows_unknown_length(tmp_path, monkeypatch, length):
    response = io.BytesIO(b"fixture")
    response.headers = {} if length is None else {"Content-Length": str(length)}
    response.length = None
    monkeypatch.setattr(core, "urlopen", lambda *a, **kw: response)
    part = tmp_path / "video.part"
    if length is None:
        core.download_direct_file("https://example.test/video", part, {})
        assert part.read_bytes() == b"fixture"
    else:
        with pytest.raises(core.VideoDownloaderError) as error:
            core.download_direct_file("https://example.test/video", part, {})
        assert error.value.code == "invalid_media"
        assert not part.exists()


@pytest.mark.parametrize("failure", [IncompleteRead(b"partial"), ConnectionResetError(), core.DownloadCancelled()])
def test_direct_read_failure_removes_partial_and_preserves_cancel(tmp_path, monkeypatch, failure):
    class Interrupted(io.BytesIO):
        headers = {}
        length = None

        def read(self, size):
            if self.tell():
                raise failure
            return super().read(size)

    monkeypatch.setattr(core, "urlopen", lambda *a, **kw: Interrupted(b"first block"))
    part = tmp_path / "video.part"
    with pytest.raises(core.VideoDownloaderError) as error:
        core.download_direct_file("https://example.test/video", part, {})
    if isinstance(failure, core.DownloadCancelled):
        assert error.value is failure
    else:
        assert error.value.code == "network_timeout"
    assert not part.exists()


def test_direct_connection_failure_refreshes_only_once(tmp_path, monkeypatch):
    url = "https://example.test/post"
    info = core.make_direct_video_info(url="https://example.test/video.mp4", webpage_url=url, title="Fixture")
    browser = resolver.BrowserResolveResult(url, url, "Fixture", None, None, url, info.url)
    resolved = resolver.ResolvedVideo(info=info, source="browser", browser_result=browser)
    connect = Mock(side_effect=URLError("connection interrupted"))
    refresh = Mock(return_value=browser)
    monkeypatch.setattr(core, "urlopen", connect)
    monkeypatch.setattr(resolver, "resolve_with_browser", refresh)
    monkeypatch.setattr(resolver, "direct_browser_fallback", lambda *args: resolved)
    with pytest.raises(core.VideoDownloaderError) as error:
        resolver.download_resolved_video(resolved, info.formats[0], tmp_path)
    assert error.value.code == "network_timeout"
    assert connect.call_count == 2
    refresh.assert_called_once_with(url)
    assert not list(tmp_path.iterdir())


def test_ytdlp_same_title_and_id_downloads_each_quality(sample_video, tmp_path, monkeypatch):
    small = tmp_path / "small.mp4"
    subprocess.run([shutil.which("ffmpeg"), "-v", "error", "-i", str(sample_video),
                    "-vf", "scale=32:32", "-c:v", "libx264", "-c:a", "copy", str(small)],
                   check=True, capture_output=True, timeout=20)
    output = tmp_path / "download"
    with media_server(small.read_bytes()) as (low, got_low), media_server(sample_video.read_bytes()) as (high, got_high):
        # Only replace extraction: exercise yt-dlp's own format selection and existing-file check.
        def extract(ydl, url, **kwargs):
            return ydl.process_ie_result({
                "id": "same", "title": "Fixture", "webpage_url": url,
                "extractor": "fixture", "extractor_key": "Fixture",
                "formats": [
                    {"format_id": "low", "url": low, "height": 32, "ext": "mp4"},
                    {"format_id": "high", "url": high, "height": 64, "ext": "mp4"},
                ],
            })

        monkeypatch.setattr(core.yt_dlp.YoutubeDL, "extract_info", extract)
        first = core.download_video("https://example.test/post", "low", output)
        second = core.download_video("https://example.test/post", "high", output)
    assert got_low.is_set() and got_high.is_set()
    assert first.files == [output / "Fixture [same].mp4"]
    assert second.files == [output / "Fixture [same] (1).mp4"]
    assert first.files[0].read_bytes() == small.read_bytes()
    assert second.files[0].read_bytes() == sample_video.read_bytes()
    assert set(output.iterdir()) == set(first.files + second.files)


@pytest.mark.parametrize("failure,code", [
    ("cancel", "download_cancelled"), ("exit", "download_failed"),
    ("missing", "output_missing"), ("stale", "output_missing"),
    ("symlink", "output_missing"), ("publish", "permission_denied"),
])
def test_ytdlp_cleans_unpublished_outputs(tmp_path, monkeypatch, failure, code):
    existing = tmp_path / "Fixture [same].mp4"
    existing.write_bytes(b"original")

    def download(ydl, urls):
        info = {"title": "Fixture", "id": "same", "ext": "mp4"}
        path = Path(ydl.prepare_filename(info))
        if failure == "stale":
            ydl.run_all_pps("after_move", {"filepath": str(existing)})
            return 0
        path.with_suffix(".part").write_bytes(b"partial")
        if failure == "missing":
            return 0
        if failure == "symlink":
            path.symlink_to(existing)
        else:
            path.write_bytes(b"new")
        ydl.run_all_pps("after_move", dict(info, filepath=str(path)))
        if failure == "cancel":
            raise core.DownloadCancelled()
        return 1 if failure == "exit" else 0

    monkeypatch.setattr(core.yt_dlp.YoutubeDL, "download", download)
    if failure == "publish":
        monkeypatch.setattr(core.os, "replace", Mock(side_effect=PermissionError("Permission denied")))
    with pytest.raises(core.VideoDownloaderError) as error:
        core.download_video("https://example.test/post", "best", tmp_path)
    assert error.value.code == code
    if failure == "cancel":
        assert isinstance(error.value, core.DownloadCancelled)
    assert list(tmp_path.iterdir()) == [existing]
    assert existing.read_bytes() == b"original"


def test_worker_cancels_stalled_transfer_without_waiting_for_socket(tmp_path):
    with media_server(b"fixture", slow=True) as (url, requested):
        def cancel_when_connected():
            if requested.is_set():
                raise core.DownloadCancelled()
        started = time.monotonic()
        with pytest.raises(core.DownloadCancelled):
            run_download_worker(resolved_media(url), None, tmp_path / "download", lambda x: None, lambda x: None, cancel_when_connected)
        assert time.monotonic() - started < 6


def test_real_iphone_conversion_keeps_source(sample_video):
    original = sample_video.read_bytes()
    output = server.iphone_output_path(sample_video)
    task = server.AgentTask(id="fixture", text="fixture", status="converting")
    server.convert_video_for_iphone(Path(shutil.which("ffmpeg")), sample_video, output, task)
    core.validate_media_file(output, "video")
    assert sample_video.read_bytes() == original
    assert task.active_process is None
    assert not output.with_name(f".{output.name}.tmp").exists()


def test_real_conversion_stop_removes_partial_not_source(sample_video, monkeypatch):
    output = server.iphone_output_path(sample_video)
    task = server.AgentTask(id="fixture", text="fixture", status="converting")
    original_run = server.run_media_process

    def slow_run(command, **kwargs):
        command.insert(command.index("-i"), "-re")
        return original_run(command, **kwargs)

    monkeypatch.setattr(server, "run_media_process", slow_run)
    def cancel():
        for _ in range(100):
            if task.active_process:
                task.cancel_requested = True
                return
            time.sleep(0.01)
    thread = threading.Thread(target=cancel)
    thread.start()
    try:
        with pytest.raises(core.DownloadCancelled):
            server.convert_video_for_iphone(Path(shutil.which("ffmpeg")), sample_video, output, task)
    finally:
        thread.join(timeout=2)
    assert sample_video.exists()
    assert not output.exists()
    assert not output.with_name(f".{output.name}.tmp").exists()
    assert task.active_process is None


def test_valid_header_without_video_stream_is_rejected(sample_video, tmp_path):
    truncated = tmp_path / "broken.mp4"
    truncated.write_bytes(sample_video.read_bytes()[:24])
    with pytest.raises(core.VideoDownloaderError):
        core.validate_media_file(truncated, "video")


def ffmpeg_postprocess_worker(send, cancel, resolved, selected, output_dir):
    os.setsid()
    process = subprocess.Popen([shutil.which("ffmpeg"), "-v", "error", "-re", "-stream_loop", "-1",
                                "-i", str(output_dir), "-c", "copy", "-f", "null", "-"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    send.send(("message", str(process.pid)))
    process.wait()


@pytest.mark.skipif(os.name == "nt", reason="POSIX process-tree integration; Windows needs device validation")
def test_worker_stops_ffmpeg_postprocessing_child(sample_video, monkeypatch):
    monkeypatch.setattr(worker, "_download", ffmpeg_postprocess_worker)
    child = []
    def cancelled():
        if child:
            raise core.DownloadCancelled()
    with pytest.raises(core.DownloadCancelled):
        worker.run_download_worker(None, None, sample_video, lambda x: None, lambda pid: child.append(pid), cancelled)
    assert child
    for _ in range(20):
        result = subprocess.run(["ps", "-p", child[0], "-o", "stat="], capture_output=True, text=True)
        if not result.stdout.strip() or result.stdout.strip().startswith("Z"):
            break
        time.sleep(0.05)
    assert not result.stdout.strip() or result.stdout.strip().startswith("Z")
