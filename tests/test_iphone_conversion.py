from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
from threading import Barrier

from fastapi import HTTPException
import pytest

from local_agent import server


@pytest.fixture
def agent(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "RUNTIME_DIR", tmp_path)
    for name in ("SETTINGS_FILE", "TOKEN_FILE", "UPDATE_STATUS_FILE"):
        monkeypatch.setattr(server, name, tmp_path / name)
    state = server.AgentState()
    monkeypatch.setattr(server, "state", state)
    monkeypatch.setattr(server, "ffmpeg_status", lambda: {"ffmpeg": "fixture-ffmpeg"})
    return state


def claimed_task(agent, source):
    task = server.AgentTask(id=source.name, text="fixture", status="converting", stage="convert",
                            result=server.DownloadResult(output_dir=source.parent, files=[source]))
    with agent.lock:
        agent.claim_conversion(task, source)
        agent.tasks[task.id] = task
    return task


def encode_fixture(command, **kwargs):
    source = Path(command[command.index("-i") + 1])
    Path(command[-1]).write_bytes(b"encoded:" + source.read_bytes())
    kwargs["on_line"]("progress=end")
    return 0, ""


def test_same_stem_converts_both_sources_concurrently(agent, tmp_path, monkeypatch):
    sources = [tmp_path / "clip.mov", tmp_path / "clip.mkv"]
    for source in sources:
        source.write_bytes(source.name.encode())
    tasks = [claimed_task(agent, source) for source in sources]
    with pytest.raises(HTTPException) as error:
        claimed_task(agent, sources[0])
    assert error.value.status_code == 409

    barrier = Barrier(2)

    def encode_together(command, **kwargs):
        result = encode_fixture(command, **kwargs)
        barrier.wait(timeout=5)
        return result

    monkeypatch.setattr(server, "run_media_process", encode_together)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(server.run_iphone_conversion_task, task.id, 0) for task in tasks]
        for future in futures:
            future.result()

    outputs = set()
    for source, task in zip(sources, tasks):
        assert task.status == "completed"
        original, output = task.result.files
        assert original == source and original.read_bytes() == source.name.encode()
        assert output.read_bytes() == b"encoded:" + source.name.encode()
        outputs.add(output)
    assert len(outputs) == 2
    assert set(tmp_path.iterdir()) == set(sources) | outputs
    assert not agent.conversion_paths


@pytest.mark.parametrize("mtime_delta", [-10, 10])
def test_conversion_never_reuses_or_replaces_existing_files(agent, tmp_path, monkeypatch, mtime_delta):
    source = tmp_path / "clip.webm"
    source.write_bytes(b"source")
    requested = server.iphone_output_path(source)
    requested.write_bytes(b"existing")
    stamp = source.stat().st_mtime + mtime_delta
    os.utime(requested, (stamp, stamp))
    legacy_temp = tmp_path / f".{requested.name}.tmp"
    legacy_temp.write_bytes(b"unrelated")
    occupied = tmp_path / f"{requested.stem} (1).mp4"
    occupied.touch()
    task = claimed_task(agent, source)
    monkeypatch.setattr(server, "run_media_process", encode_fixture)
    server.run_iphone_conversion_task(task.id, 0)

    assert task.status == "completed"
    assert requested.read_bytes() == b"existing"
    assert legacy_temp.read_bytes() == b"unrelated"
    assert occupied.read_bytes() == b""
    output = tmp_path / f"{requested.stem} (2).mp4"
    assert task.result.files == [source, output]
    assert output.read_bytes() == b"encoded:source"


def test_destination_appearing_during_conversion_is_preserved(agent, tmp_path, monkeypatch):
    source = tmp_path / "clip.mp4"
    source.write_bytes(b"source")
    requested = server.iphone_output_path(source)
    task = claimed_task(agent, source)

    def encode(command, **kwargs):
        result = encode_fixture(command, **kwargs)
        requested.symlink_to(source)
        return result

    monkeypatch.setattr(server, "run_media_process", encode)
    server.run_iphone_conversion_task(task.id, 0)
    assert task.status == "completed"
    assert requested.is_symlink() and source.read_bytes() == b"source"
    assert task.result.files[-1].read_bytes() == b"encoded:source"


@pytest.mark.parametrize("outcome", ["cancelled", "failed"])
def test_publication_stops_on_cancel_or_save_error(agent, tmp_path, monkeypatch, outcome):
    source = tmp_path / "clip.mov"
    source.write_bytes(b"source")
    requested = server.iphone_output_path(source)
    requested.write_bytes(b"existing")
    task = claimed_task(agent, source)
    attempts = []

    def publish(temp_path, candidate):
        attempts.append(candidate)
        if candidate == requested:
            if outcome == "cancelled":
                server.cancel_download(task.id)
            raise FileExistsError()
        raise PermissionError()

    monkeypatch.setattr(server, "run_media_process", encode_fixture)
    monkeypatch.setattr(server.os, "rename" if os.name == "nt" else "link", publish)
    server.run_iphone_conversion_task(task.id, 0)
    assert len(attempts) == (1 if outcome == "cancelled" else 2)
    assert task.status == outcome
    assert task.result.files == [source]
    assert requested.read_bytes() == b"existing"
    assert set(tmp_path.iterdir()) == {source, requested}
    assert not agent.conversion_paths


@pytest.mark.parametrize("outcome", ["cancelled", "failed"])
def test_unsuccessful_conversion_cleans_only_own_files(agent, tmp_path, monkeypatch, outcome):
    source = tmp_path / "clip.mov"
    source.write_bytes(b"source")
    task = claimed_task(agent, source)

    def encode(command, **kwargs):
        encode_fixture(command, **kwargs)
        if outcome == "cancelled":
            server.cancel_download(task.id)
            return 0, ""
        return 1, "fixture failure"

    monkeypatch.setattr(server, "run_media_process", encode)
    server.run_iphone_conversion_task(task.id, 0)
    assert task.status == outcome
    assert "正在" not in task.progress.get("text", "")
    assert task.result.files == [source]
    assert source.read_bytes() == b"source"
    assert list(tmp_path.iterdir()) == [source]
    assert not agent.conversion_paths
