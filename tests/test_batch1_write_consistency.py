import asyncio
import importlib.util
import subprocess
import sys
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI, UploadFile
from PIL import Image
from typer.testing import CliRunner

from novelvideo.api.routes import files, freezone, ingest, model_gateway
from novelvideo.api.schemas import IngestStart
from novelvideo.cli import app as cli
from novelvideo.freezone import canvas_store, workflow_drafts, workflow_runs
from novelvideo.freezone import jobs
from novelvideo.ports.local.project import ProjectLifecycleConflict, SQLiteProjectRegistry
from novelvideo.sqlite_store import CharacterVersionConflict, SQLiteStore
from novelvideo.models import NovelCharacter
from novelvideo.task_backend.runners import video
from novelvideo.task_state import TaskStateManager

from test_batch1_v2_contracts import _project


def test_workflow_hash_normalizes_only_crlf(tmp_path, monkeypatch):
    script = Path(__file__).resolve().parents[1] / "scripts" / "generate_workflow_contract.py"
    spec = importlib.util.spec_from_file_location("batch1_workflow_generator", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    raw = module.SOURCE.read_bytes().replace(b"\r\n", b"\n")
    source = tmp_path / "workflow.json"
    monkeypatch.setattr(module, "SOURCE", source)
    source.write_bytes(raw)
    lf = module.generated_outputs()
    windows = raw.replace(b"\n", b"\r\n")
    source.write_bytes(windows)
    assert module.generated_outputs() == lf
    assert source.read_bytes() == windows


@pytest.mark.parametrize("command", ["api", "serve"])
def test_cli_listener_precedence(command, monkeypatch):
    import uvicorn

    calls = []
    monkeypatch.setattr(uvicorn, "run", lambda *_args, **kwargs: calls.append(kwargs))
    monkeypatch.delenv("NOVELVIDEO_API_HOST", raising=False)
    monkeypatch.delenv("NOVELVIDEO_API_PORT", raising=False)
    runner = CliRunner()
    assert runner.invoke(cli, [command]).exit_code == 0
    assert (calls[-1]["host"], calls[-1]["port"]) == ("127.0.0.1", 8780)
    monkeypatch.setenv("NOVELVIDEO_API_HOST", "localhost")
    monkeypatch.setenv("NOVELVIDEO_API_PORT", "9123")
    response = runner.invoke(cli, [command])
    assert response.exit_code == 0
    assert "localhost:9123" in response.stdout
    assert (calls[-1]["host"], calls[-1]["port"]) == ("localhost", 9123)
    assert runner.invoke(cli, [command, "--host", "0.0.0.0", "--port", "8123"]).exit_code == 0
    assert (calls[-1]["host"], calls[-1]["port"]) == ("0.0.0.0", 8123)
    assert runner.invoke(cli, [command, "--port", "0"]).exit_code == 2


async def test_media_validates_bytes_and_signs_same_disposition(tmp_path, monkeypatch):
    app = FastAPI()
    app.include_router(files.router)
    app.dependency_overrides[files.get_api_user] = lambda: {"id": "local"}
    monkeypatch.setattr(files, "resolve_project_scope", lambda *args, **kwargs: asyncio.sleep(
        0, result=SimpleNamespace(project_dir=tmp_path),
    ))
    path = tmp_path / "frame.png"
    Image.new("RGB", (4, 4)).save(path)
    forged = tmp_path / "forged.png"
    forged.write_text("<html>document</html>", encoding="utf-8")
    url = "/projects/local/media/"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(url + path.name, headers={"Range": "bytes=0-3"})
        assert response.status_code == 206
        assert response.headers["Content-Disposition"] == "inline"
        assert response.headers["X-Content-Type-Options"] == "nosniff"
        assert response.content == b"\x89PNG"
        response = await client.get(url + forged.name)
        assert response.headers["Content-Disposition"].startswith("attachment")
        assert response.headers["Content-Type"] == "application/octet-stream"
        from novelvideo.utils import oss_client

        signed = []

        def presign(path, version, *, response_headers):
            signed.append(response_headers)
            return "https://storage.example/media"

        monkeypatch.setattr(oss_client, "maybe_presign_static", presign)
        response = await client.get(url + forged.name)
        assert response.status_code == 302
        assert signed[-1]["response-content-disposition"] == response.headers["Content-Disposition"]
        assert signed[-1]["response-content-type"] == "application/octet-stream"


@pytest.mark.parametrize("method", ["PUT", "PATCH"])
async def test_canvas_endpoint_replay_preserves_workflow_and_original_receipt(tmp_path, monkeypatch, method):
    ctx = _project(tmp_path)
    ctx.state_dir.mkdir()
    path = f"/projects/{ctx.project_id}/freezone/canvases/canvas-a"
    app = FastAPI()
    app.include_router(freezone.router)
    app.dependency_overrides[freezone.get_api_user] = lambda: {"id": "user-a", "username": "alice"}

    async def resolve(*_args, **_kwargs):
        return ctx, "alice", "demo", ctx.output_dir, str(ctx.output_dir)

    monkeypatch.setattr(freezone, "_resolve_freezone_project", resolve)
    canvas_store.save_canvas(
        ctx.state_dir, "canvas-a", base_revision=None,
        build_payload=lambda _existing: {
            "canvas_id": "canvas-a", "project_id": ctx.project_id,
            "revision": 1, "nodes": [{"id": "node-a", "type": "text"}], "edges": [],
        },
    )
    run = workflow_runs.create_workflow_run(
        project_dir=ctx.state_dir, project_id=ctx.project_id, canvas_id="canvas-a",
        actions=[{"action_id": "step-a", "node_id": "node-a", "action": "generate"}],
    )
    body = {"base_revision": 1, "client_save_id": "save-a"}
    if method == "PUT":
        body.update(nodes=[{"id": "node-a", "type": "text"}], edges=[])
    else:
        body.update(metadata={"name": "new name"})
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        initial = await client.request(method, path, json=body)
        assert initial.status_code == 200, initial.text
        original = initial.json()
        middle = await client.put(path, json={
            "base_revision": original["data"]["revision"], "client_save_id": "later",
            "nodes": [{"id": "node-a", "type": "text"}, {"id": "node-b", "type": "text"}], "edges": [],
        })
        assert middle.status_code == 200, middle.text
        events = freezone._canvas_event_log_path(ctx.state_dir, "canvas-a").read_bytes()
        replay = await client.request(method, path, json=body)
        assert replay.json() == original
        assert freezone._canvas_event_log_path(ctx.state_dir, "canvas-a").read_bytes() == events
        conflict = await client.request(method, path, json={**body, "base_revision": 7})
        assert conflict.json()["detail"]["code"] == "canvas_idempotency_conflict"
    persisted = workflow_runs.read_workflow_run(project_dir=ctx.state_dir, canvas_id="canvas-a", run_id=run["run_id"])
    assert persisted["status"] == "running"


async def test_project_purge_claim_fences_restore_and_recovers_expired_isolation(tmp_path, monkeypatch):
    from novelvideo import config

    for key in ("OUTPUT", "STATE", "RUNTIME"):
        monkeypatch.setattr(config, f"{key}_DIR", str(tmp_path / key.lower()))
    registry = SQLiteProjectRegistry()
    project = await registry.create_project(owner_user_id="local", owner_username="alice", name="demo")
    await registry.update_project_status(project.id, "deleted")
    path = Path(project.output_dir)
    path.mkdir(parents=True)
    (path / "file").write_text("original")
    token = await registry.claim_lifecycle(project.id, "purge", [path])
    isolated = registry.isolate_purge(project.id, token)
    assert not path.exists()
    with pytest.raises(ProjectLifecycleConflict):
        await registry.claim_lifecycle(project.id, "active")
    with registry._sync_registry() as db, db:
        db.execute("UPDATE project_lifecycle_claims SET expires_at = 0")
    restore = await registry.claim_lifecycle(project.id, "active")
    assert (path / "file").read_text() == "original"
    assert not isolated[0][1].exists()
    with pytest.raises(ProjectLifecycleConflict):
        await registry.commit_purge(project.id, token)
    await registry.update_project_status(project.id, "active", lifecycle_token=restore)
    await registry.release_lifecycle(project.id, restore)
    await registry.update_project_status(project.id, "deleted")
    token = await registry.claim_lifecycle(project.id, "purge", [path])
    registry.isolate_purge(project.id, token)
    assert (await registry.commit_purge(project.id, token)).purged_at
    await registry.cleanup_purged_project(project.id)
    with pytest.raises(ProjectLifecycleConflict, match="project_already_purged"):
        await registry.claim_lifecycle(project.id, "active")


async def test_character_patch_merges_columns_and_rolls_back_rename(tmp_path, monkeypatch):
    first = SQLiteStore("local/demo", output_dir=str(tmp_path), state_dir=str(tmp_path / "state"))
    second = SQLiteStore("local/demo", output_dir=str(tmp_path), state_dir=str(tmp_path / "state"))
    try:
        await first.initialize()
        await second.initialize()
        await first.add_character(NovelCharacter(name="Alice"))
        original = (await first.list_characters())[0].updated_at
        await asyncio.gather(
            first.patch_character_fields("Alice", {"description": "description"}),
            second.patch_character_fields("Alice", {"face_prompt": "portrait"}),
        )
        row = (await first.list_characters())[0]
        assert (row.description, row.face_prompt) == ("description", "portrait")
        with pytest.raises(CharacterVersionConflict):
            await first.patch_character_fields("Alice", {"description": "old"}, base_version=original)

        async def failed(*_args, **_kwargs):
            raise RuntimeError("cascade fault")

        monkeypatch.setattr(first, "_cascade_character_rename", failed)
        with pytest.raises(RuntimeError, match="cascade fault"):
            await first.patch_character_fields("Alice", {"description": "lost"}, new_name="Other")
        assert [(row.name, row.description) for row in await second.list_characters()] == [("Alice", "description")]
    finally:
        await first.close()
        await second.close()


async def test_novel_upload_id_keeps_preview_and_enqueue_on_original_bytes(tmp_path, monkeypatch):
    ctx = _project(tmp_path)
    ctx.state_dir.mkdir()
    batches = []

    async def resolve(*_args, **_kwargs):
        return SimpleNamespace(ctx=ctx, project_dir=ctx.output_dir, state_dir=ctx.state_dir)

    class Backend:
        async def enqueue_project_task(self, ctx, **kwargs):
            batches.append(kwargs["payload"])
            return SimpleNamespace(task_state=SimpleNamespace(task_id="task"), backend="inline", queue=None)

    monkeypatch.setattr(ingest, "resolve_project_scope", resolve)
    monkeypatch.setattr(ingest, "get_task_backend", Backend)
    user = {"username": "alice"}
    a = "第一章 前半\n秦王入宫。\n第二章 后半\n宫门起风。".encode()
    b = "第一章 新稿\n今夜众人启程。\n第二章 新章\n他们抵达码头。".encode()
    old = await ingest.upload_novel(ctx.project_id, UploadFile(BytesIO(a), filename="novel.txt"), "narrated", user)
    new = await ingest.upload_novel(ctx.project_id, UploadFile(BytesIO(b), filename="novel.txt"), "narrated", user)
    assert old["data"]["upload_id"] != new["data"]["upload_id"]
    assert "秦王入宫" in old["data"]["chapters"][0]["content"]
    await ingest.start_ingest(ctx.project_id, IngestStart(
        upload_id=old["data"]["upload_id"], rebuild=True, spine_template="narrated",
    ), user)
    await ingest.start_ingest(ctx.project_id, IngestStart(filename="novel.txt"), user)
    assert [Path(job["novel_path"]).read_bytes() for job in batches] == [a, b]
    assert batches[0]["sha256"] == old["data"]["sha256"]
    assert batches[0]["billing"]["billable_chars"] == ingest.count_billable_novel_chars(a.decode())


def test_workflow_confirmation_reclaims_lease_and_rejects_stale_binder(tmp_path):
    from test_freezone_workflow_drafts import _compiled

    draft = workflow_drafts.create_workflow_draft(
        project_dir=tmp_path, project_id="p", canvas_id="default",
        intent={"skill_id": "video-ad", "user_goal": "Create one shot"}, compiled=_compiled(),
    )
    target = {"project_dir": tmp_path, "canvas_id": "default", "draft_id": draft["draft_id"]}
    original, _ = workflow_drafts.claim_workflow_draft_confirmation(**target, revision=1)
    renewed, _ = workflow_drafts.claim_workflow_draft_confirmation(
        **target, revision=1, reclaim=True, now=original["confirmation_lease_until"] + 1,
    )
    assert original["confirmation_started_at"] == renewed["confirmation_started_at"]
    kwargs = dict(task_id="stable-task", root_task_id="stable-task",
                  expected_confirmation_started_at=original["confirmation_started_at"])
    with pytest.raises(ValueError, match="lease changed"):
        workflow_drafts.bind_workflow_draft_task(
            **target, **kwargs, expected_lease_token=original["confirmation_lease_token"],
        )
    bound = workflow_drafts.bind_workflow_draft_task(
        **target, **kwargs, expected_lease_token=renewed["confirmation_lease_token"],
    )
    assert bound["task_id"] == "stable-task"


def test_compose_failure_preserves_existing_output(tmp_path, monkeypatch):
    ctx = _project(tmp_path)
    manager = TaskStateManager()
    source = ctx.output_dir / "videos" / "beats" / "ep001" / "beat_01.mp4"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"beat")
    final = ctx.output_dir / "videos" / "episodes" / "ep001_final.mp4"
    final.parent.mkdir(parents=True)
    final.write_bytes(b"published")
    task, _ = manager.reserve_task_for_project(ctx, "compose_episode", 1)
    manager.begin_task_execution_for_project(ctx, "compose_episode", 1, expected_task_id=task.task_id)

    def subprocess_result(cmd, **_kwargs):
        if cmd[0] == "ffprobe":
            return SimpleNamespace(returncode=0, stdout="1.00\n", stderr="")
        dest = Path(cmd[-1])
        dest.write_bytes(b"broken")
        return SimpleNamespace(returncode=int(dest.name == final.name), stdout="", stderr="encoder failed")

    monkeypatch.setattr(video, "get_task_manager", lambda: manager)
    monkeypatch.setattr(video, "run_project_subprocess", subprocess_result)
    monkeypatch.setattr(video, "raise_if_envelope_cancel_requested", lambda *_args, **_kwargs: None)
    with pytest.raises(RuntimeError, match="encoder failed"):
        video.run_compose_episode({
            "episode": 1, "task_type": "compose_episode", "__run_task_id": task.task_id,
            "payload": {"beats": [{"beat_number": 1}]},
        }, ctx)
    assert final.read_bytes() == b"published"
    assert list(final.parent.iterdir()) == [final]


async def test_cancelled_media_subprocess_is_reaped(monkeypatch):
    from novelvideo.task_backend import subprocesses

    process_created = asyncio.Event()
    loop = asyncio.get_running_loop()
    processes = []
    real_popen = subprocess.Popen

    def capture(args, *rest, **kwargs):
        process = real_popen(args, *rest, **kwargs)
        if args[0] == sys.executable:
            processes.append(process)
            loop.call_soon_threadsafe(process_created.set)
        return process

    monkeypatch.setattr(subprocesses.subprocess, "Popen", capture)
    task = asyncio.create_task(subprocesses.run_project_subprocess_async(
        [sys.executable, "-c", "import time; time.sleep(30)"], timeout=10,
    ))
    await asyncio.wait_for(process_created.wait(), 3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 5)
    assert processes[0].poll() is not None


@pytest.mark.parametrize("outcome", ["empty", "cancelled", "valid"])
async def test_frame_extraction_cleans_staging_on_cancel_or_invalid_output(tmp_path, monkeypatch, outcome):
    source = tmp_path / "source.mp4"
    source.write_bytes(b"video source")

    async def fake_run(cmd, **_kwargs):
        target = Path(cmd[-1].replace("%03d", "000"))
        if outcome == "empty":
            return
        Image.new("RGB", (4, 4)).save(target)
        if outcome == "cancelled":
            raise asyncio.CancelledError

    monkeypatch.setattr(jobs, "_run_cmd", fake_run)
    monkeypatch.setattr(jobs, "_sample_evenly", lambda *_args: asyncio.sleep(0, result=[]))
    output = jobs.outputs_dir(tmp_path, "freezone_extract")
    call = jobs.run_freezone_extract_frames(project_dir=tmp_path, job_id="test", video_path=source, max_frames=1)
    if outcome == "valid":
        (frame,) = await call
        assert frame.relative_to(output).as_posix() == "test/scene_000.png"
        assert frame.is_file()
    else:
        with pytest.raises(asyncio.CancelledError if outcome == "cancelled" else RuntimeError):
            await call
        assert not list(output.iterdir())
    assert not list(output.glob(".frames-*"))


async def test_comfyui_async_sync_timeout_cancels_network_and_keeps_loop_live(monkeypatch):
    entered = asyncio.Event()
    stopped = asyncio.Event()

    class SlowChannels:
        def __init__(self, *_args):
            pass

        async def connect(self):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

    monkeypatch.setattr(model_gateway, "get_provisioner_config", lambda: object())
    monkeypatch.setattr(model_gateway, "AsyncNewApiChannels", SlowChannels)
    monkeypatch.setattr(model_gateway, "_COMFYUI_SYNC_SECONDS", 0.1)
    task = asyncio.create_task(model_gateway._sync_comfyui_channels([{}]))
    await asyncio.wait_for(entered.wait(), 1)
    assert not task.done()
    with pytest.raises(TimeoutError):
        await task
    assert stopped.is_set()
