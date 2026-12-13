from __future__ import annotations

import asyncio
import stat
import threading
from contextlib import contextmanager
from datetime import datetime
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException, UploadFile

from novelvideo.api.routes import freezone
from novelvideo.freezone import paths as freezone_paths
from novelvideo.utils.windows_paths import extended_windows_path


def _stub_freezone_upload_context(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    safe_filename: str | None = "asset.bin",
) -> None:
    async def resolve_project(*_args, **_kwargs):
        return (
            SimpleNamespace(project_id="proj-demo"),
            "admin",
            "demo",
            tmp_path,
            str(tmp_path),
        )

    monkeypatch.setattr(freezone, "_resolve_freezone_project", resolve_project)
    if safe_filename is not None:
        monkeypatch.setattr(
            freezone,
            "safe_upload_filename",
            lambda _filename: safe_filename,
        )
    monkeypatch.setattr(
        freezone,
        "make_static_url_for_context",
        lambda _ctx, rel, *, local_path: f"/media/{rel}",
    )


def _staged_open_wrapper(callback):
    original_open = Path.open

    class Writer:
        def __init__(self, stream):
            self.stream = stream

        def write(self, content):
            return callback(self.stream.write, content)

    @contextmanager
    def staged_open(path, mode, *args, **kwargs):
        with original_open(path, mode, *args, **kwargs) as stream:
            yield Writer(stream)

    def wrapped(path, mode="r", *args, **kwargs):
        if mode == "wb" and path.name.startswith(".upload-"):
            return staged_open(path, mode, *args, **kwargs)
        return original_open(path, mode, *args, **kwargs)

    return wrapped


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [b"1234", b"12345"])
async def test_reference_file_stages_in_chunks_and_checks_exact_limit(tmp_path, monkeypatch, payload):
    _stub_freezone_upload_context(tmp_path, monkeypatch)
    monkeypatch.setattr(freezone, "REFERENCE_FILE_MAX_BYTES", 4)
    monkeypatch.setattr(freezone, "_UPLOAD_READ_CHUNK_BYTES", 2)
    upload = UploadFile(filename="reference.pdf", file=BytesIO(payload))
    upload_dir = tmp_path / "freezone" / "_uploads"
    if len(payload) == 4:
        result = await freezone.freezone_reference_file_upload("demo", upload, {"username": "admin"})
        assert result["data"]["size"] == 4
        assert (upload_dir / "asset.bin").read_bytes() == payload
    else:
        with pytest.raises(HTTPException) as err:
            await freezone.freezone_reference_file_upload("demo", upload, {"username": "admin"})
        assert err.value.status_code == 413
        assert err.value.detail["code"] == "upload_too_large"
        assert err.value.detail["field"] == "file"
        assert err.value.detail["observed_bytes"] == 5
        assert not list(upload_dir.iterdir())
        assert not (upload_dir.parent / "_upload_index").exists()
    assert not list(upload_dir.glob(".upload-*"))


@pytest.mark.asyncio
async def test_freezone_upload_writes_off_event_loop_and_preserves_response(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_freezone_upload_context(tmp_path, monkeypatch)
    event_loop_thread = threading.get_ident()
    operation_threads: dict[str, list[int]] = {
        "mkdir": [],
        "stage": [],
        "write": [],
        "replace": [],
    }
    original_mkdir = Path.mkdir
    original_create_staged_upload_file = freezone.create_staged_upload_file
    original_replace = Path.replace

    def record_mkdir(path: Path, *args, **kwargs) -> None:
        operation_threads["mkdir"].append(threading.get_ident())
        original_mkdir(path, *args, **kwargs)

    def record_staging(*args, **kwargs) -> Path:
        operation_threads["stage"].append(threading.get_ident())
        return original_create_staged_upload_file(*args, **kwargs)

    def record_write_thread(write, contents: bytes) -> int:
        operation_threads["write"].append(threading.get_ident())
        return write(contents)

    def record_replace(path: Path, target: Path) -> Path:
        operation_threads["replace"].append(threading.get_ident())
        return original_replace(path, target)

    monkeypatch.setattr(Path, "mkdir", record_mkdir)
    monkeypatch.setattr(freezone, "create_staged_upload_file", record_staging)
    monkeypatch.setattr(Path, "open", _staged_open_wrapper(record_write_thread))
    monkeypatch.setattr(Path, "replace", record_replace)

    result = await freezone._save_freezone_upload(
        "demo",
        UploadFile(filename="asset.bin", file=BytesIO(b"payload")),
        {"username": "admin"},
    )

    assert result == {
        "ok": True,
        "data": {
            "url": "/media/freezone/_uploads/asset.bin",
            "filename": "asset.bin",
            "size": 7,
        },
    }
    assert all(operation_threads.values())
    assert all(
        thread_id != event_loop_thread
        for threads in operation_threads.values()
        for thread_id in threads
    )
    assert (tmp_path / "freezone" / "_uploads" / "asset.bin").read_bytes() == b"payload"


@pytest.mark.asyncio
async def test_freezone_upload_keeps_event_loop_schedulable_during_slow_write(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_freezone_upload_context(tmp_path, monkeypatch)
    write_started = threading.Event()
    event_loop_resumed = threading.Event()
    release_write = threading.Event()
    coordinator_errors: list[str] = []

    def slow_write(write, contents: bytes) -> int:
        write_started.set()
        assert release_write.wait(timeout=2)
        return write(contents)

    def release_after_event_loop_progress() -> None:
        if not event_loop_resumed.wait(timeout=1):
            coordinator_errors.append(
                "event loop did not resume while disk write was blocked"
            )
        release_write.set()

    monkeypatch.setattr(Path, "open", _staged_open_wrapper(slow_write))
    coordinator = threading.Thread(
        target=release_after_event_loop_progress, daemon=True
    )
    coordinator.start()
    task = asyncio.create_task(
        freezone._save_freezone_upload(
            "demo",
            UploadFile(filename="asset.bin", file=BytesIO(b"payload")),
            {"username": "admin"},
        )
    )
    try:
        assert await asyncio.to_thread(write_started.wait, 2)
        event_loop_resumed.set()
        assert (await task)["ok"] is True
    finally:
        release_write.set()
        await asyncio.gather(task, return_exceptions=True)
        coordinator.join(timeout=2)

    assert coordinator_errors == []


@pytest.mark.asyncio
async def test_freezone_upload_failure_removes_partial_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_freezone_upload_context(tmp_path, monkeypatch)
    upload_dir = tmp_path / "freezone" / "_uploads"
    upload_dir.mkdir(parents=True)
    target = upload_dir / "asset.bin"
    target.write_bytes(b"original")
    target.chmod(0o640)
    original_mode = stat.S_IMODE(target.stat().st_mode)

    def fail_after_partial_write(write, _contents: bytes) -> int:
        write(b"partial")
        raise OSError("disk full")

    monkeypatch.setattr(Path, "open", _staged_open_wrapper(fail_after_partial_write))

    with pytest.raises(OSError, match="disk full"):
        await freezone._save_freezone_upload(
            "demo",
            UploadFile(filename="asset.bin", file=BytesIO(b"payload")),
            {"username": "admin"},
        )

    assert target.read_bytes() == b"original"
    assert stat.S_IMODE(target.stat().st_mode) == original_mode
    assert list(upload_dir.iterdir()) == [target]


@pytest.mark.asyncio
async def test_freezone_upload_accepts_long_legal_filename_without_staging_overflow(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 9, 16, 12, 34, 56, 123456, tzinfo=tz)

    tmp_path = extended_windows_path(tmp_path)
    _stub_freezone_upload_context(tmp_path, monkeypatch, safe_filename=None)
    monkeypatch.setattr(freezone_paths, "datetime", FixedDatetime)
    original_name = f"{'a' * 200}.png"
    expected_filename = f"20260916_123456_123456_{'a' * 200}.png"
    assert len(expected_filename.encode()) == 227
    upload_dir = tmp_path / "freezone" / "_uploads"
    upload_dir.mkdir(parents=True)
    target = upload_dir / expected_filename
    target.write_bytes(b"original")
    target.chmod(0o640)
    original_mode = stat.S_IMODE(target.stat().st_mode)

    result = await freezone.freezone_upload(
        project="demo",
        file=UploadFile(filename=original_name, file=BytesIO(b"payload")),
        user={"username": "admin"},
    )

    assert result == {
        "ok": True,
        "data": {
            "url": f"/media/freezone/_uploads/{expected_filename}",
            "filename": expected_filename,
            "size": 7,
        },
    }
    assert target.read_bytes() == b"payload"
    assert stat.S_IMODE(target.stat().st_mode) == original_mode
    assert list(upload_dir.iterdir()) == [target]


@pytest.mark.asyncio
async def test_freezone_upload_keeps_both_files_when_the_same_name_is_uploaded_twice(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同名再传一次不能顶掉上一份：预演台的模型、动作都是按原文件名上传的，
    而第一份的 URL 早已写进场景存了盘。"""
    tmp_path = extended_windows_path(tmp_path)
    _stub_freezone_upload_context(tmp_path, monkeypatch, safe_filename=None)

    async def upload(contents: bytes) -> dict:
        result = await freezone.freezone_upload(
            project="demo",
            file=UploadFile(filename="chair.glb", file=BytesIO(contents)),
            user={"username": "admin"},
        )
        return result["data"]

    first = await upload(b"first chair")
    second = await upload(b"second chair")

    assert first["url"] != second["url"]
    upload_dir = tmp_path / "freezone" / "_uploads"
    assert (upload_dir / first["filename"]).read_bytes() == b"first chair"
    assert (upload_dir / second["filename"]).read_bytes() == b"second chair"
    assert first["filename"].endswith("_chair.glb")
    assert second["filename"].endswith("_chair.glb")


@pytest.mark.asyncio
async def test_cancelled_freezone_upload_finishes_cleanup_before_reraising(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_freezone_upload_context(tmp_path, monkeypatch)
    write_started = threading.Event()
    release_write = threading.Event()

    def held_write(write, contents: bytes) -> int:
        write_started.set()
        assert release_write.wait(timeout=2)
        return write(contents)

    monkeypatch.setattr(Path, "open", _staged_open_wrapper(held_write))
    task = asyncio.create_task(
        freezone._save_freezone_upload(
            "demo",
            UploadFile(filename="asset.bin", file=BytesIO(b"payload")),
            {"username": "admin"},
        )
    )
    try:
        assert await asyncio.to_thread(write_started.wait, 2)
        task.cancel("client-disconnected")
        await asyncio.sleep(0)
        assert not task.done()
    finally:
        release_write.set()

    with pytest.raises(asyncio.CancelledError) as exc_info:
        await task

    assert exc_info.value.args == ("client-disconnected",)
    upload_dir = tmp_path / "freezone" / "_uploads"
    assert list(upload_dir.iterdir()) == []
    assert not (upload_dir.parent / "_upload_index").exists()


@pytest.mark.asyncio
async def test_freezone_image_upload_returns_dimensions_and_prewarms_variants(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from PIL import Image
    from novelvideo.utils import thumbnails

    _stub_freezone_upload_context(tmp_path, monkeypatch, safe_filename="shot.png")
    buf = BytesIO()
    Image.new("RGB", (2000, 1000), color=(40, 160, 80)).save(buf, format="PNG")
    buf.seek(0)

    result = await freezone.freezone_upload(
        project="demo",
        file=UploadFile(filename="shot.png", file=buf),
        user={"username": "admin"},
    )

    assert result["ok"] is True
    assert result["data"]["width"] == 2000
    assert result["data"]["height"] == 1000
    source = tmp_path / "freezone" / "_uploads" / "shot.png"
    for variant in ("card", "thumb2x", "thumb"):
        assert thumbnails.fresh_thumbnail(tmp_path, source, variant) is not None


@pytest.mark.asyncio
async def test_freezone_upload_check_and_dedup_reuse_identical_image_bytes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import hashlib
    from PIL import Image
    from novelvideo.api.schemas import FreezoneUploadCheckRequest

    tmp_path = extended_windows_path(tmp_path)
    _stub_freezone_upload_context(tmp_path, monkeypatch, safe_filename=None)
    buf = BytesIO()
    Image.new("RGB", (1600, 900), color=(90, 50, 210)).save(buf, format="PNG")
    raw_bytes = buf.getvalue()
    sha256_hex = hashlib.sha256(raw_bytes).hexdigest()

    miss = await freezone.freezone_upload_check(
        project="demo",
        body=FreezoneUploadCheckRequest(sha256=sha256_hex, size=len(raw_bytes), filename="a.png"),
        user={"username": "admin"},
    )
    assert miss == {"ok": True, "data": {"found": False}}

    first = await freezone.freezone_upload(
        project="demo",
        file=UploadFile(filename="a.png", file=BytesIO(raw_bytes)),
        user={"username": "admin"},
    )
    assert first["ok"] is True

    hit = await freezone.freezone_upload_check(
        project="demo",
        body=FreezoneUploadCheckRequest(sha256=sha256_hex, size=len(raw_bytes), filename="b.png"),
        user={"username": "admin"},
    )
    assert hit["ok"] is True
    assert hit["data"]["found"] is True
    assert hit["data"]["url"] == first["data"]["url"]
    assert hit["data"]["width"] == 1600
    assert hit["data"]["height"] == 900
    assert hit["data"]["deduplicated"] is True

    second = await freezone.freezone_upload(
        project="demo",
        file=UploadFile(filename="b.png", file=BytesIO(raw_bytes)),
        user={"username": "admin"},
    )
    assert second["ok"] is True
    assert second["data"]["deduplicated"] is True
    assert second["data"]["url"] == first["data"]["url"]
    upload_dir = tmp_path / "freezone" / "_uploads"
    assert len(list(upload_dir.iterdir())) == 1


@pytest.mark.asyncio
async def test_freezone_prewarm_thumbnails_endpoint_queues_all_tiers_and_skips_invalid(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from PIL import Image
    from novelvideo.api.schemas import FreezoneThumbnailPrewarmRequest
    from novelvideo.utils import thumbnails

    tmp_path = extended_windows_path(tmp_path)
    _stub_freezone_upload_context(tmp_path, monkeypatch, safe_filename=None)
    source = tmp_path / "freezone" / "_outputs" / "scene.png"
    source.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (2400, 1350), color=(40, 120, 80)).save(source, format="PNG")

    queued_calls: list[tuple[Path, tuple[str, ...]]] = []
    monkeypatch.setattr(
        thumbnails,
        "prewarm",
        lambda _project_dir, path, variants=(): (
            queued_calls.append((path, tuple(variants))) or len(tuple(variants))
        ),
    )

    resp = await freezone.freezone_prewarm_thumbnails(
        project="demo",
        body=FreezoneThumbnailPrewarmRequest(
            urls=[
                "/static/projects/demo/freezone/_outputs/scene.png",
                "/static/projects/demo/freezone/_outputs/scene.png?v=1",
                "https://evil.example.com/outside.png",
                "/static/projects/other/freezone/_outputs/missing.png",
            ]
        ),
        user={"username": "admin"},
    )

    assert resp == {"ok": True, "data": {"queued": 3}}
    assert queued_calls == [(source, ("card", "thumb2x", "thumb"))]
