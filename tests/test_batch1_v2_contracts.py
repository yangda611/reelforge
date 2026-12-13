import asyncio
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from uuid import uuid4

import anyio
import httpx
from fastapi import FastAPI
from starlette.requests import Request

from novelvideo.api.routes import chat, config, tasks
from novelvideo.chat.store import ChatScope
from novelvideo.project_context import ProjectContext
from novelvideo.task_identity import project_task_state_key
from novelvideo.task_state import TaskStateManager, get_project_task_db_path_for_context


def _project(tmp_path):
    return ProjectContext(
        project_id="project-a", project_name="demo", owner_type="user", owner_id="user-a",
        owner_username="alice", requester_user_id="user-a", requester_username="alice",
        requester_principals=(("user", "user-a"),), effective_role="owner",
        home_node_id="local", output_dir=tmp_path / "out", state_dir=tmp_path / "state",
        runtime_dir=tmp_path / "runtime", is_home_node=True,
    )


def test_concurrent_terminal_transitions_and_retry_preserve_run_identity(tmp_path):
    ctx = _project(tmp_path)
    manager = TaskStateManager()
    first, _ = manager.reserve_task_for_project(ctx, "compose_episode", 1)
    assert manager.begin_task_execution_for_project(ctx, "compose_episode", 1, expected_task_id=first.task_id)
    assert not manager.begin_task_execution_for_project(ctx, "compose_episode", 1, expected_task_id=first.task_id)
    with ThreadPoolExecutor(max_workers=2) as pool:
        done = pool.submit(manager.complete_task_for_project, ctx, "compose_episode", 1,
                           expected_task_id=first.task_id)
        cancel = pool.submit(manager.update_progress_for_project, ctx, "compose_episode", 1,
                             status="cancelled", expected_task_id=first.task_id)
        assert int(done.result()) + int(cancel.result()) == 1
    second, _ = manager.reserve_task_for_project(ctx, "compose_episode", 1)
    assert second.task_id != first.task_id
    assert not manager.fail_task_for_project(ctx, "compose_episode", 1, expected_task_id=first.task_id)
    key = project_task_state_key("compose_episode", ctx.project_id, 1)
    assert manager.get_task_feed_entry(ctx, key, first.task_id)[0].status in {"completed", "cancelled"}
    assert manager.get_task_feed_entry(ctx, key, None)[0].task_id == second.task_id


def test_task_feed_migrates_old_database_under_two_initializers(tmp_path):
    ctx = _project(tmp_path)
    db = get_project_task_db_path_for_context(ctx)
    db.parent.mkdir(parents=True)
    with sqlite3.connect(db) as conn:
        conn.execute("""
            CREATE TABLE task_states (
              task_key TEXT PRIMARY KEY, task_id TEXT, task_type TEXT, username TEXT, project TEXT,
              episode INTEGER, beat_num INTEGER, status TEXT, progress REAL, current_task TEXT,
              result_json TEXT, error TEXT, logs_json TEXT, created_at TEXT, updated_at TEXT,
              completed_at TEXT, expires_at TEXT
            )
        """)
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(lambda _: TaskStateManager().read_task_feed(ctx), range(2))) == [
            (0, [], []), (0, [], []),
        ]


def test_inline_restart_recovers_same_delivery_and_fences_prior_generation(tmp_path, monkeypatch):
    import novelvideo.task_state as task_state

    ctx = _project(tmp_path)
    manager = TaskStateManager()
    state, _ = manager.reserve_task_for_project(
        ctx, "ingest_fast", 1, metadata={"backend": "inline"}, inline_delivery=("mainline", {"value": "input"}),
    )
    with manager._connect_context(ctx) as conn:
        conn.execute("UPDATE inline_task_deliveries SET lease_until = 0")
    monkeypatch.setattr(task_state, "_INLINE_PROCESS_ID", "replacement-process")
    restarted = TaskStateManager()
    recovered = restarted.recover_inline_deliveries(ctx)
    current, surface, payload = recovered[0]
    assert (current.task_id, surface, payload) == (state.task_id, "mainline", {"value": "input"})
    assert current.metadata["lease_generation"] == 2
    assert restarted.recover_inline_deliveries(ctx) == []
    assert not restarted.begin_task_execution_for_project(
        ctx, "ingest_fast", 1, expected_task_id=state.task_id, lease_generation=1,
    )
    assert restarted.begin_task_execution_for_project(
        ctx, "ingest_fast", 1, expected_task_id=state.task_id, lease_generation=2,
    )


async def test_tasks_v2_http_sse_replay_expiry_and_redaction(tmp_path, monkeypatch):
    ctx = _project(tmp_path)
    manager = TaskStateManager()
    principal = {"id": "user-a", "username": "alice"}

    async def resolve(**_kwargs):
        return ctx

    def collect(generator):
        return SimpleNamespace(generator=generator, headers={})

    monkeypatch.setattr(tasks, "get_task_manager", lambda: manager)
    monkeypatch.setattr(tasks, "resolve_project_context", resolve)
    monkeypatch.setattr(tasks, "shutdown_aware_sse_response", collect)
    app = FastAPI()
    app.include_router(tasks.router, prefix="/api/v1")
    app.include_router(config.router, prefix="/api/v1")
    app.dependency_overrides[tasks.get_api_user] = lambda: principal
    base = "/api/v1/projects/project-a/tasks"
    task, _ = manager.reserve_task_for_project(ctx, "compose_episode", 1)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get("/api/v1/config")).json()["data"]["api_contracts"] == {
            "tasks": 2,
            "chat_cancel": 2,
            "batch_video": 2,
            "episode_compose": 2,
        }
        response = await client.get(base, params={"contract": 2})
        assert response.headers["Cache-Control"] == "private, no-store"
        cursor = response.json()["snapshot_version"]
        assert cursor == response.json()["data"][0]["version"]
        assert "username" not in response.json()["data"][0]
        assert manager.fail_task_for_project(
            ctx, "compose_episode", 1, expected_task_id=task.task_id,
            error="raw traceback C:\\private\\secret", logs=["Bearer test-secret", "public log"],
            metadata={"api_key": "private-key", "error_code": "encoder_failure"},
        )
        request = Request({"type": "http", "headers": [(b"last-event-id", cursor.encode())]})
        stream = await tasks.stream_project_tasks(
            ctx.project_id, request, interval=0.5, heartbeat_sec=1, user=principal, contract=2, after="invalid",
        )
        events = stream.generator(anyio.Event())
        changed = await anext(events)
        await events.aclose()
        state = json.loads(changed["data"])
        assert changed["event"] == "task_updated"
        assert changed["id"] == state["version"]
        assert state["status"] == "failed"
        assert state["error_code"] == "encoder_failure"
        assert "secret" not in changed["data"] and "private" not in changed["data"]
        assert "public log" in state["logs"]
        with manager._connect_context(ctx) as conn:
            conn.execute("UPDATE task_states SET expires_at = '2000-01-01T00:00:00Z'")
        path = base + "/compose_episode/1"
        expired = await client.get(path, params={"contract": 2, "task_id": task.task_id})
        assert expired.json() == {"ok": True, "data": None, "reason": "expired"}
        with manager._connect_context(ctx) as conn:
            conn.execute("UPDATE task_feed_events SET recorded_at = unixepoch() - 3601 WHERE version <= ?", (state["version"],))
        request = Request({"type": "http", "headers": []})
        stream = await tasks.stream_project_task(
            ctx.project_id, "compose_episode", 1, request, beat_num=None, scope=None,
            interval=0.5, user=principal, contract=2, after=cursor, task_id=task.task_id,
            heartbeat_sec=1,
        )
        events = stream.generator(anyio.Event())
        snapshot = await anext(events)
        await events.aclose()
        assert snapshot["event"] == "snapshot"
        assert json.loads(snapshot["data"]) == {"snapshot_version": snapshot["id"], "tasks": []}


async def test_chat_cancel_v2_targets_scope_and_reconnect_reports_terminal(monkeypatch):
    user = {"id": "user-a", "username": "alice"}
    turn_id = str(uuid4())
    scope_a = ChatScope.from_payload({"kind": "project", "id": "p", "surface": "freezone", "canvasId": "a"})
    scope_b = ChatScope.from_payload({"kind": "project", "id": "p", "surface": "freezone", "canvasId": "b"})
    started = {scope_a: asyncio.Event(), scope_b: asyncio.Event()}
    release = asyncio.Event()

    async def project(*_args, **_kwargs):
        return SimpleNamespace(project_id="p")

    async def history(*_args, **_kwargs):
        return [{"role": "user"}]

    class Socket:
        def __init__(self):
            self.frames = []

        async def send_json(self, payload):
            self.frames.append(payload)

    async def execute(scope):
        started[scope].set()
        await release.wait()

    monkeypatch.setattr(chat, "_project_context_for_scope", project)
    monkeypatch.setattr(chat, "_history", history)
    sockets = [Socket(), Socket()]
    workers = [asyncio.create_task(chat._run_live_chat_turn(
        socket, user, scope, turn_id, lambda scope=scope: execute(scope),
    )) for socket, scope in zip(sockets, (scope_a, scope_b))]
    await asyncio.gather(*(event.wait() for event in started.values()))
    app = FastAPI()
    app.include_router(chat.router, prefix="/api/v1")
    app.dependency_overrides[chat.get_api_user] = lambda: user
    path = "/api/v1/chat/cancel?contract=2"
    body = {"scope": {"kind": "project", "id": "p", "surface": "freezone", "canvas_id": "a"}, "turn_id": turn_id}
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            invalid = await client.post(path, json={"turn_id": turn_id})
            assert invalid.json()["detail"]["code"] == "chat_cancel_invalid_target"
            response = await client.post(path, json=body)
            assert response.status_code == 202
            assert response.json()["data"]["scope"] == scope_a.to_dict()
            await workers[0]
            assert not workers[1].done()
            response = await client.post(path, json=body)
            assert response.status_code == 409
            assert response.json()["detail"]["code"] == "chat_turn_already_terminal"
        reconnect = Socket()
        await chat._send_scope_changed(reconnect, user, "alice", scope_a, turn_id)
        assert reconnect.frames[0]["turn_status"] == {"turn_id": turn_id, "status": "cancelled"}
        assert reconnect.frames[0]["history"] == [{"role": "user"}]
    finally:
        release.set()
        await asyncio.gather(*workers)
    assert [socket.frames[-1]["status"] for socket in sockets] == ["cancelled", "completed"]
