"""Regression tests for Batch 2 backend & ops contracts (BE-16/17/19, OPS-06/09/11/12/16/19/20)."""

from __future__ import annotations

import json
import logging
import subprocess
import sys
import zipfile
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from novelvideo.api.app import _validate_frontend_dist, create_app
from novelvideo.api.deps import ProjectResolution
from novelvideo.api.routes import config as config_route
from novelvideo.api.routes import generation, web
from novelvideo.export import episode_export
from novelvideo.freezone import studio
from novelvideo.gateway_errors import GatewayModelError
from novelvideo.ports.local.tasks import InlineTaskBackend
from novelvideo.project_context import ProjectContext
from novelvideo.security import sandbox_wrap
from novelvideo.task_backend import run_core
from novelvideo.task_backend.limits import ProjectTaskLimitExceeded
from novelvideo.task_backend.runners import video
from novelvideo.task_state import TaskStateManager
from novelvideo.utils.error_redaction import (
    redact_query_string,
    redact_sensitive_text,
    rotate_log_file_if_oversized,
)
from novelvideo.utils.ffmpeg import escape_ffmpeg_filter_path, resolve_media_tool


def _project_ctx(tmp_path: Path) -> ProjectContext:
    ctx = ProjectContext(
        project_id="proj-b2",
        project_name="demo",
        owner_type="user",
        owner_id="user-1",
        owner_username="alice",
        requester_user_id="user-1",
        requester_username="alice",
        requester_principals=(("user", "user-1"),),
        effective_role="owner",
        home_node_id="local",
        output_dir=tmp_path / "out",
        state_dir=tmp_path / "state",
        runtime_dir=tmp_path / "runtime",
        is_home_node=True,
    )
    ctx.output_dir.mkdir(parents=True, exist_ok=True)
    ctx.state_dir.mkdir(parents=True, exist_ok=True)
    ctx.runtime_dir.mkdir(parents=True, exist_ok=True)
    return ctx


class _FakeBeatStore:
    def __init__(self, beats: list[dict], state_dir: Path) -> None:
        self._beats = beats
        self.state_dir = state_dir

    async def get_beats_as_dicts(self, episode_num: int) -> list[dict]:
        _ = episode_num
        return [dict(b) for b in self._beats]

    async def close(self) -> None:
        return None


# ---------------------------------------------------------------------------
# BE-16: Batch video generation ?contract=2
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_batch_video_v2_invalid_selection_returns_422(tmp_path, monkeypatch):
    ctx = _project_ctx(tmp_path)
    app = FastAPI()
    app.include_router(generation.router, prefix="/api/v1")
    app.dependency_overrides[generation.get_api_user] = lambda: {"id": "user-1", "username": "alice"}

    async def fake_resolve(_project, _user, *, required_role="editor"):
        _ = required_role
        return ProjectResolution(
            ctx=ctx,
            username="alice",
            project_name="demo",
            project_dir=ctx.output_dir,
            output_dir=str(ctx.output_dir),
            state_dir=str(ctx.state_dir),
            runtime_dir=str(ctx.runtime_dir),
        )

    monkeypatch.setattr(generation, "_resolve_generation_project", fake_resolve)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        for bad_selection in ([], [0], [1, -2]):
            res = await client.post(
                "/api/v1/projects/proj-b2/episodes/1/videos/batch-generate?contract=2",
                json={"beat_numbers": bad_selection},
            )
            assert res.status_code == 422
            assert res.json()["detail"]["code"] == "batch_invalid_beat_selection"


@pytest.mark.asyncio
async def test_batch_video_v2_per_item_results_and_429_all_deferred(tmp_path, monkeypatch):
    ctx = _project_ctx(tmp_path)
    manager = TaskStateManager()
    beats = [
        {"beat_number": 1, "narration_segment": "A"},
        {"beat_number": 2, "narration_segment": "B"},
        {"beat_number": 3, "narration_segment": "C"},
        {"beat_number": 4, "narration_segment": "D"},
        {"beat_number": 5, "narration_segment": "E"},
    ]
    # Beat 1 already has a video file on disk.
    beat1_video = ctx.output_dir / "videos" / "beats" / "ep001" / "beat_01.mp4"
    beat1_video.parent.mkdir(parents=True, exist_ok=True)
    beat1_video.write_bytes(b"existing-video")

    # Beat 2 already has an active single_video task.
    active_task, _ = manager.reserve_task_for_project(ctx, "single_video", 1, beat_num=2)

    async def fake_resolve(_project, _user, *, required_role="editor"):
        _ = required_role
        return ProjectResolution(
            ctx=ctx,
            username="alice",
            project_name="demo",
            project_dir=ctx.output_dir,
            output_dir=str(ctx.output_dir),
            state_dir=str(ctx.state_dir),
            runtime_dir=str(ctx.runtime_dir),
        )

    async def fake_store(_ctx, **_kwargs):
        return _FakeBeatStore(beats, ctx.state_dir)

    async def fake_enqueue_single(**kwargs):
        beat_num = kwargs["beat_num"]
        if beat_num == 3:
            return {
                "ok": True,
                "task_id": "task-beat-3",
                "task_key": "single_video:proj-b2:1:3",
            }
        if beat_num == 4:
            return {"ok": False, "error": "Beat 4 缺少视频提示词"}
        if beat_num == 5:
            raise ProjectTaskLimitExceeded(project_id=ctx.project_id, queue_kind="video", limit=1, active=1)
        return {"ok": True, "task_id": f"task-{beat_num}", "task_key": f"k-{beat_num}"}

    monkeypatch.setattr(generation, "_resolve_generation_project", fake_resolve)
    monkeypatch.setattr(generation, "make_sqlite_store_for_context", fake_store)
    monkeypatch.setattr(generation, "enqueue_single_beat_video_for_context", fake_enqueue_single)
    monkeypatch.setattr("novelvideo.task_state.get_task_manager", lambda: manager)

    app = FastAPI()
    app.include_router(generation.router, prefix="/api/v1")
    app.include_router(config_route.router, prefix="/api/v1")
    app.dependency_overrides[generation.get_api_user] = lambda: {"id": "user-1", "username": "alice"}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        cfg = await client.get("/api/v1/config")
        assert cfg.json()["data"]["api_contracts"] == {
            "tasks": 2,
            "chat_cancel": 2,
            "batch_video": 2,
            "episode_compose": 2,
        }

        mixed = await client.post(
            "/api/v1/projects/proj-b2/episodes/1/videos/batch-generate?contract=2",
            json={"beat_numbers": [1, 2, 3, 4, 5, 99], "only_missing": True},
        )
        assert mixed.status_code == 200
        data = mixed.json()["data"]
        assert data["skipped_beats"] == [1, 2]
        assert [item["beat_number"] for item in data["enqueued"]] == [3]
        assert data["deferred_beats"] == [5]
        by_beat = {item["beat_number"]: item for item in data["results"]}
        assert by_beat[1] == {"beat_number": 1, "status": "skipped", "code": "video_already_exists"}
        assert by_beat[2]["status"] == "skipped"
        assert by_beat[2]["code"] == "video_task_already_active"
        assert by_beat[2]["task_id"] == active_task.task_id
        assert by_beat[3]["status"] == "enqueued"
        assert by_beat[3]["task_id"] == "task-beat-3"
        assert by_beat[4]["status"] == "failed"
        assert by_beat[4]["code"] == "video_prompt_missing"
        assert by_beat[5]["status"] == "deferred"
        assert by_beat[5]["code"] == "project_task_limit_exceeded"
        assert by_beat[5]["retryable"] is True
        assert by_beat[99]["status"] == "failed"
        assert by_beat[99]["code"] == "beat_not_found"

        # When ALL requested beats are deferred due to capacity, contract=2 returns 429.
        all_deferred = await client.post(
            "/api/v1/projects/proj-b2/episodes/1/videos/batch-generate?contract=2",
            json={"beat_numbers": [5], "only_missing": True},
        )
        assert all_deferred.status_code == 429
        detail = all_deferred.json()["detail"]
        assert detail["code"] == "batch_video_capacity_limited"
        assert detail["deferred_beats"] == [5]
        assert detail["results"][0]["status"] == "deferred"
        assert detail["results"][0]["retryable"] is True

        # v1 default stays 200 without results array.
        v1 = await client.post(
            "/api/v1/projects/proj-b2/episodes/1/videos/batch-generate",
            json={"beat_numbers": [5], "only_missing": True},
        )
        assert v1.status_code == 200
        assert "results" not in v1.json()["data"]


# ---------------------------------------------------------------------------
# BE-17: Episode compose ?contract=2, subtitle burn-in, unified SRT timeline
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_compose_v2_blocks_missing_clips_and_returns_effective_options(tmp_path, monkeypatch):
    ctx = _project_ctx(tmp_path)
    beats = [
        {"beat_number": 1, "narration_segment": "第一句"},
        {"beat_number": 2, "narration_segment": ""},
        {"beat_number": 3, "narration_segment": "第三句"},
    ]
    beat1 = ctx.output_dir / "videos" / "beats" / "ep001" / "beat_01.mp4"
    beat1.parent.mkdir(parents=True, exist_ok=True)
    beat1.write_bytes(b"clip1")

    enqueued_payloads: list[dict] = []

    class _FakeBackend:
        async def enqueue_project_task(self, _ctx, **kwargs):
            enqueued_payloads.append(kwargs["payload"])
            return SimpleNamespace(
                task_state=SimpleNamespace(task_id="compose-task-1"),
                backend="inline",
                queue="ffmpeg",
            )

    async def fake_resolve(_project, _user, *, required_role="editor"):
        _ = required_role
        return ProjectResolution(
            ctx=ctx,
            username="alice",
            project_name="demo",
            project_dir=ctx.output_dir,
            output_dir=str(ctx.output_dir),
            state_dir=str(ctx.state_dir),
            runtime_dir=str(ctx.runtime_dir),
        )

    async def fake_store(_ctx, **_kwargs):
        return _FakeBeatStore(beats, ctx.state_dir)

    monkeypatch.setattr(generation, "_resolve_generation_project", fake_resolve)
    monkeypatch.setattr(generation, "make_sqlite_store_for_context", fake_store)
    monkeypatch.setattr(generation, "get_task_backend", lambda: _FakeBackend())

    app = FastAPI()
    app.include_router(generation.router, prefix="/api/v1")
    app.dependency_overrides[generation.get_api_user] = lambda: {"id": "user-1", "username": "alice"}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        missing_res = await client.post(
            "/api/v1/projects/proj-b2/episodes/1/videos/compose?contract=2",
            json={"add_subtitles": True, "resolution": "1080x1920"},
        )
        assert missing_res.status_code == 409
        assert missing_res.json()["detail"]["code"] == "compose_missing_clips"
        assert missing_res.json()["detail"]["missing_beat_numbers"] == [2, 3]
        assert not enqueued_payloads

        # Add remaining clips -> succeeds with effective_options and require_all_clips=True.
        (beat1.parent / "beat_02.mp4").write_bytes(b"clip2")
        (beat1.parent / "beat_03.mp4").write_bytes(b"clip3")
        ok_res = await client.post(
            "/api/v1/projects/proj-b2/episodes/1/videos/compose?contract=2",
            json={"add_subtitles": True, "resolution": "1080x1920"},
        )
        assert ok_res.status_code == 200
        body = ok_res.json()
        assert body["effective_options"] == {"add_subtitles": True, "resolution": "1080x1920"}
        assert enqueued_payloads[-1]["require_all_clips"] is True


@pytest.mark.parametrize(
    ("add_subtitles", "beats", "subtitle_fail", "expected_status"),
    [
        (True, [{"beat_number": 1, "narration_segment": "你好"}, {"beat_number": 2, "narration_segment": ""}, {"beat_number": 3, "narration_segment": "世界"}], False, "applied"),
        (True, [{"beat_number": 1, "narration_segment": ""}], False, "no_cues"),
        (False, [{"beat_number": 1, "narration_segment": "你好"}], False, "disabled"),
        (True, [{"beat_number": 1, "narration_segment": "你好"}], True, "failed"),
    ],
)
def test_compose_runner_subtitle_burn_in_and_failure_codes(
    tmp_path, monkeypatch, add_subtitles, beats, subtitle_fail, expected_status
):
    ctx = _project_ctx(tmp_path)
    manager = TaskStateManager()
    beat_dir = ctx.output_dir / "videos" / "beats" / "ep001"
    beat_dir.mkdir(parents=True, exist_ok=True)
    for b in beats:
        (beat_dir / f"beat_{b['beat_number']:02d}.mp4").write_bytes(b"clip")

    final = ctx.output_dir / "videos" / "episodes" / "ep001_final.mp4"
    final.parent.mkdir(parents=True, exist_ok=True)
    final.write_bytes(b"old-final")

    commands: list[list[str]] = []
    captured_srt: list[str] = []

    def fake_subprocess(cmd, **_kwargs):
        commands.append(cmd)
        if cmd[0] == "ffprobe":
            if "stream=codec_type" in cmd:
                return SimpleNamespace(returncode=0, stdout="video\n", stderr="")
            if "-select_streams" in cmd and "v:0" in cmd:
                return SimpleNamespace(returncode=0, stdout="3.0\n", stderr="")
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if "-vf" in cmd and "subtitles=" in cmd[cmd.index("-vf") + 1]:
            vf = cmd[cmd.index("-vf") + 1]
            assert "subtitles=filename='" in vf
            # Read generated staged SRT to inspect unified silent-beat timeline.
            srt_candidates = list(Path(cmd[-1]).parent.glob("*.srt"))
            if srt_candidates:
                captured_srt.append(srt_candidates[0].read_text(encoding="utf-8"))
            if subtitle_fail:
                return SimpleNamespace(returncode=1, stdout="", stderr="libass failed")
        Path(cmd[-1]).write_bytes(b"new-final")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(video, "get_task_manager", lambda: manager)
    monkeypatch.setattr(video, "run_project_subprocess", fake_subprocess)
    monkeypatch.setattr(video, "raise_if_envelope_cancel_requested", lambda *_a, **_k: None)

    envelope = {
        "episode": 1,
        "task_type": "compose_episode",
        "payload": {
            "output_dir": str(ctx.output_dir),
            "beats": beats,
            "add_subtitles": add_subtitles,
            "require_all_clips": True,
        },
    }
    if expected_status == "failed":
        with pytest.raises(video.ComposeEpisodeError) as exc_info:
            video.run_compose_episode(envelope, ctx)
        assert exc_info.value.error_code == "compose_subtitle_failed"
        _, meta, _ = run_core._project_task_failure_for_exception(exc_info.value)
        assert meta["error_code"] == "compose_subtitle_failed"
        assert final.read_bytes() == b"old-final"
    else:
        result = video.run_compose_episode(envelope, ctx)
        assert result["subtitle_status"] == expected_status
        assert result["subtitles_applied"] is (expected_status == "applied")
        assert final.read_bytes() == b"new-final"
        if expected_status == "applied":
            assert captured_srt
            assert "00:00:00,000 --> 00:00:03,000\n你好" in captured_srt[0]
            # Beat 2 is silent (3.0s) -> Beat 3 must start at 00:00:06,000, not 00:00:03,000!
            assert "00:00:06,000 --> 00:00:09,000\n世界" in captured_srt[0]


def test_compose_runner_runtime_missing_clip_preserves_old_mp4(tmp_path, monkeypatch):
    ctx = _project_ctx(tmp_path)
    final = ctx.output_dir / "videos" / "episodes" / "ep001_final.mp4"
    final.parent.mkdir(parents=True, exist_ok=True)
    final.write_bytes(b"published")
    beat_dir = ctx.output_dir / "videos" / "beats" / "ep001"
    beat_dir.mkdir(parents=True, exist_ok=True)
    (beat_dir / "beat_01.mp4").write_bytes(b"clip1")

    with pytest.raises(video.ComposeEpisodeError) as exc_info:
        video.run_compose_episode(
            {
                "episode": 1,
                "task_type": "compose_episode",
                "payload": {
                    "output_dir": str(ctx.output_dir),
                    "beats": [{"beat_number": 1}, {"beat_number": 2}],
                    "require_all_clips": True,
                },
            },
            ctx,
        )
    assert exc_info.value.error_code == "compose_missing_clips"
    assert exc_info.value.details["missing_beat_numbers"] == [2]
    _, meta, _ = run_core._project_task_failure_for_exception(exc_info.value)
    assert meta["error_code"] == "compose_missing_clips"
    assert meta["missing_beat_numbers"] == [2]
    assert final.read_bytes() == b"published"


@pytest.mark.asyncio
async def test_export_srt_and_zip_share_unified_silent_beat_timeline(tmp_path, monkeypatch):
    ctx = _project_ctx(tmp_path)
    beats = [
        {"beat_number": 1, "narration_segment": "开场白"},
        {"beat_number": 2, "narration_segment": ""},
        {"beat_number": 3, "narration_segment": "第二句"},
    ]
    beat_dir = ctx.output_dir / "videos" / "beats" / "ep001"
    beat_dir.mkdir(parents=True, exist_ok=True)
    for b in beats:
        (beat_dir / f"beat_{b['beat_number']:02d}.mp4").write_bytes(b"clip")

    durations = {"beat_01.mp4": 3.5, "beat_02.mp4": 4.0, "beat_03.mp4": 2.5}
    monkeypatch.setattr(
        episode_export,
        "_probe_video_clip_duration_sync",
        lambda path, **_kw: durations.get(Path(path).name),
    )

    async def fake_resolve(_project, _user, *, required_role="viewer"):
        _ = required_role
        return ProjectResolution(
            ctx=ctx,
            username="alice",
            project_name="demo",
            project_dir=ctx.output_dir,
            output_dir=str(ctx.output_dir),
            state_dir=str(ctx.state_dir),
            runtime_dir=str(ctx.runtime_dir),
        )

    async def fake_store(_ctx, **_kwargs):
        return _FakeBeatStore(beats, ctx.state_dir)

    monkeypatch.setattr(generation, "_resolve_generation_project", fake_resolve)
    monkeypatch.setattr(generation, "make_sqlite_store_for_context", fake_store)

    app = FastAPI()
    app.include_router(generation.router, prefix="/api/v1")
    app.dependency_overrides[generation.get_api_user] = lambda: {"id": "user-1", "username": "alice"}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        srt_res = await client.get("/api/v1/projects/proj-b2/episodes/1/export/srt")
        assert srt_res.status_code == 200
        srt_text = srt_res.text
        assert "1\n00:00:00,000 --> 00:00:03,500\n开场白\n" in srt_text
        assert "2\n00:00:07,500 --> 00:00:10,000\n第二句\n" in srt_text

        zip_res = await client.post("/api/v1/projects/proj-b2/episodes/1/export/zip")
        assert zip_res.status_code == 200
        with zipfile.ZipFile(BytesIO(zip_res.content)) as zf:
            zip_srt = zf.read("ep001.srt").decode("utf-8")
        assert zip_srt == srt_text


# ---------------------------------------------------------------------------
# BE-19: Web fetch error mapping & bounded charset fallback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_web_fetch_maps_invalid_url_upstream_and_unknown_charset(monkeypatch):
    app = FastAPI()
    app.include_router(web.router, prefix="/api/v1")
    app.dependency_overrides[web.get_api_user] = lambda: {"id": "user-1", "username": "alice"}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        # Malformed IPv6 / invalid port must map to 400, never 500.
        for bad_url in ("http://[::1", "http://example.com:99999", "ftp://example.com/a"):
            res = await client.post("/api/v1/web/fetch", json={"url": bad_url})
            assert res.status_code == 400

        # Private address maps to 400.
        priv = await client.post("/api/v1/web/fetch", json={"url": "http://127.0.0.1/secret"})
        assert priv.status_code == 400

        # Upstream 503 maps to 502; unknown charset falls back to bounded UTF-8 (200).
        import aiohttp
        from novelvideo.utils import media_download

        monkeypatch.setattr(media_download, "validate_public_http_url", lambda _u: None)
        monkeypatch.setattr(media_download, "public_http_session_options", lambda: {})

        state = {"status": 503, "content_type": "text/html", "body": b""}

        class _FakeResponse:
            def __init__(self):
                self.status = state["status"]
                self.headers = {"Content-Type": state["content_type"]}
                self.url = "https://example.com/page"
                self.content = SimpleNamespace(read=self._read)

            async def _read(self, n):
                return state["body"][:n]

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        class _FakeSession:
            def __init__(self, **_kwargs):
                pass

            def get(self, *_args, **_kwargs):
                return _FakeResponse()

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        monkeypatch.setattr(aiohttp, "ClientSession", _FakeSession)

        upstream = await client.post("/api/v1/web/fetch", json={"url": "https://example.com/down"})
        assert upstream.status_code == 502

        state.update(
            status=200,
            content_type="text/html; charset=bogus-unknown-charset-999",
            body="<html><title>示例</title><body><p>正文回退解码</p></body></html>".encode("utf-8"),
        )
        ok = await client.post("/api/v1/web/fetch", json={"url": "https://example.com/ok"})
        assert ok.status_code == 200
        assert "正文回退解码" in ok.json()["data"]["text"]


# ---------------------------------------------------------------------------
# OPS-06: Hermes sandbox preflight, /readyz, /api/v1/config
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_hermes_sandbox_readiness_policy_and_observability(monkeypatch):
    monkeypatch.delenv("SUPERTALE_ENV", raising=False)
    monkeypatch.delenv("ST_CONTROL_PLANE_DSN", raising=False)
    monkeypatch.delenv("SUPERTALE_ALLOW_UNSANDBOXED", raising=False)
    monkeypatch.delenv("SUPERTALE_LINUX_SANDBOX", raising=False)
    monkeypatch.delenv("DRAMACLAW_FRONTEND_DIST", raising=False)
    monkeypatch.setattr(sandbox_wrap.platform, "system", lambda: "Windows")

    app = create_app()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        # Codex backend is never blocked by Hermes sandbox policy.
        monkeypatch.setenv("DRAMACLAW_CHAT_BACKEND", "codex")
        r = await client.get("/readyz")
        assert r.status_code == 200
        assert r.json()["hermes_sandbox"]["mode"] == "not_applicable"

        # Hermes on CE without opt-in fails closed.
        monkeypatch.setenv("DRAMACLAW_CHAT_BACKEND", "hermes")
        r = await client.get("/readyz")
        assert r.status_code == 503
        assert r.json()["hermes_sandbox"]["mode"] == "blocked"

        # Hermes on CE WITH opt-in degrades cleanly and is observable in /readyz & /config.
        monkeypatch.setenv("SUPERTALE_ALLOW_UNSANDBOXED", "1")
        r = await client.get("/readyz")
        assert r.status_code == 200
        assert r.json()["hermes_sandbox"]["mode"] == "degraded_unsandboxed"
        assert r.json()["hermes_sandbox"]["degraded"] is True
        cfg = await client.get("/api/v1/config")
        assert cfg.json()["data"]["hermes_sandbox"]["mode"] == "degraded_unsandboxed"

        # EE / production fails closed even if SUPERTALE_ALLOW_UNSANDBOXED=1 is set.
        monkeypatch.setenv("ST_CONTROL_PLANE_DSN", "postgres://cp/db")
        r = await client.get("/readyz")
        assert r.status_code == 503
        assert r.json()["hermes_sandbox"]["mode"] == "blocked"
        assert r.json()["hermes_sandbox"]["required"] is True


# ---------------------------------------------------------------------------
# OPS-09 + OPS-20: API shutdown draining, task backend drain, owned Studio reap
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_api_draining_rejects_new_requests_and_readyz_reports_draining(monkeypatch):
    monkeypatch.delenv("DRAMACLAW_FRONTEND_DIST", raising=False)
    monkeypatch.setenv("DRAMACLAW_CHAT_BACKEND", "codex")
    app = create_app()
    app.state.draining = True

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get("/healthz")).status_code == 200
        ready = await client.get("/readyz")
        assert ready.status_code == 503
        assert ready.json()["status"] == "draining"
        api_res = await client.get("/api/v1/config")
        assert api_res.status_code == 503
        assert api_res.json()["detail"]["code"] == "service_draining"


@pytest.mark.asyncio
async def test_inline_task_backend_shutdown_stops_new_tasks_and_drains(tmp_path):
    ctx = _project_ctx(tmp_path)
    backend = InlineTaskBackend()
    summary = await backend.shutdown(drain_timeout_seconds=0.1)
    assert summary["cancelled_queued"] == 0
    with pytest.raises(RuntimeError, match="shutting down"):
        await backend.enqueue_project_task(ctx, task_type="compose_episode", product_surface="mainline")
    backend.accept_tasks()
    assert backend._accepting_tasks is True


@pytest.mark.asyncio
async def test_shutdown_owned_studio_reaps_only_owned_process(tmp_path, monkeypatch):
    monkeypatch.setattr(studio, "_state_dir", lambda: tmp_path)
    # External Studio state belonging to another PID must NOT be touched.
    external_state = {"pid": 999999, "owner_pid": 888888, "origin": "http://127.0.0.1:4747"}
    studio._state_file().write_text(json.dumps(external_state), encoding="utf-8")
    assert await studio.shutdown_owned_studio() == 0
    assert studio._state_file().exists()

    # Spawn a real sleep subprocess registered as owned -> must be terminated.
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        studio._register_owned_studio_proc(proc)
        studio._state_file().write_text(
            json.dumps({"pid": proc.pid, "owner_pid": 1, "origin": "http://127.0.0.1:4747"}),
            encoding="utf-8",
        )
        stopped = await studio.shutdown_owned_studio()
        assert stopped == 1
        assert proc.poll() is not None
        assert not studio._state_file().exists()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


# ---------------------------------------------------------------------------
# OPS-11 + OPS-12: FFMPEG_PATH resolution & Windows filter path escaping
# ---------------------------------------------------------------------------


def test_resolve_media_tool_honors_ffmpeg_path_and_sibling_ffprobe(tmp_path):
    suffix = ".exe" if sys.platform == "win32" else ""
    ffmpeg_bin = tmp_path / f"ffmpeg{suffix}"
    ffprobe_bin = tmp_path / f"ffprobe{suffix}"
    ffmpeg_bin.write_text("", encoding="utf-8")
    ffprobe_bin.write_text("", encoding="utf-8")

    env = {"FFMPEG_PATH": str(ffmpeg_bin), "PATH": ""}
    assert resolve_media_tool("ffmpeg", env=env) == str(ffmpeg_bin)
    assert resolve_media_tool("ffprobe", env=env) == str(ffprobe_bin)


def test_escape_ffmpeg_filter_path_handles_windows_spaces_cjk_and_quotes():
    escaped = escape_ffmpeg_filter_path(r"C:\Users\Alice\我的 视频\ep [1],'s=a.srt")
    assert escaped.startswith("'") and escaped.endswith("'")
    assert "\\" not in escaped.replace("\\:", "").replace("\\=", "").replace("'\\\\\\''", "")
    assert "C\\:/Users/Alice/我的 视频/ep [1]," in escaped
    assert "\\=" in escaped
    assert "'\\\\\\''" in escaped


# ---------------------------------------------------------------------------
# OPS-16: Portable frontend dist integrity validation
# ---------------------------------------------------------------------------


def test_validate_frontend_dist_rejects_incomplete_or_corrupt_dist(tmp_path):
    with pytest.raises(RuntimeError, match="does not exist"):
        _validate_frontend_dist(tmp_path / "missing")

    dist = tmp_path / "dist"
    dist.mkdir()
    with pytest.raises(RuntimeError, match="index.html"):
        _validate_frontend_dist(dist)

    (dist / "index.html").write_text("<html><script src='/assets/app.js'></script></html>", encoding="utf-8")
    with pytest.raises(RuntimeError, match="assets"):
        _validate_frontend_dist(dist)

    (dist / "assets").mkdir()
    (dist / "assets" / "other.js").write_text("1", encoding="utf-8")
    with pytest.raises(RuntimeError, match="missing referenced asset"):
        _validate_frontend_dist(dist)

    (dist / "assets" / "app.js").write_text("console.log(1)", encoding="utf-8")
    (dist / "manifest.json").write_text("{corrupt", encoding="utf-8")
    with pytest.raises(RuntimeError, match="corrupt"):
        _validate_frontend_dist(dist)

    (dist / "manifest.json").write_text(json.dumps({"index.html": {"file": "assets/missing.js"}}), encoding="utf-8")
    with pytest.raises(RuntimeError, match="missing referenced asset"):
        _validate_frontend_dist(dist)

    (dist / "manifest.json").write_text(json.dumps({"index.html": {"file": "assets/app.js"}}), encoding="utf-8")
    assert _validate_frontend_dist(dist) == dist.resolve()


# ---------------------------------------------------------------------------
# OPS-19: Python log redaction & subservice log rotation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_log_redaction_and_subservice_log_rotation(tmp_path, monkeypatch, caplog):
    # Query redaction preserves benign params and strips tokens & signed URL params.
    sanitized_query = redact_query_string("st_thumb=sm&token=secret-jwt&X-Amz-Signature=deadbeef&v=2")
    assert "st_thumb=sm" in sanitized_query
    assert "v=2" in sanitized_query
    assert "secret-jwt" not in sanitized_query
    assert "deadbeef" not in sanitized_query

    # Text redaction strips Authorization headers, keys, and signed URLs.
    raw = (
        "Authorization: Bearer top-secret-token "
        "https://bucket.example/a.mp4?X-Amz-Signature=sig123&token=tok456 "
        "api_key=sk-abcdef1234567890"
    )
    redacted = redact_sensitive_text(raw)
    for secret in ("top-secret-token", "sig123", "tok456", "sk-abcdef1234567890"):
        assert secret not in redacted

    # Media access log redacts query tokens; GatewayModelError redacts gatewayMessage.
    monkeypatch.delenv("DRAMACLAW_FRONTEND_DIST", raising=False)
    app = create_app()

    @app.get("/api/v1/test-gateway-boom")
    async def _boom():
        raise GatewayModelError(
            model="test-model",
            gateway_status=502,
            gateway_message="upstream failed Authorization: Bearer gw-secret-999",
        )

    with caplog.at_level(logging.INFO, logger="novelvideo.api.app"):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            await client.get("/static/projects/p1/a.png?token=media-secret-xyz&st_thumb=sm")
            err = await client.get("/api/v1/test-gateway-boom")
            assert err.status_code == 502
            assert "gw-secret-999" not in err.text

    media_logs = "\n".join(rec.getMessage() for rec in caplog.records if "resource request" in rec.getMessage())
    assert "media-secret-xyz" not in media_logs
    assert "st_thumb=sm" in media_logs

    # Log rotation caps file size and keeps bounded backups.
    log_path = tmp_path / "studio.log"
    log_path.write_bytes(b"A" * 2048)
    assert rotate_log_file_if_oversized(log_path, max_bytes=1024, backups=2) is True
    assert not log_path.exists()
    assert (tmp_path / "studio.log.1").read_bytes() == b"A" * 2048
    log_path.write_bytes(b"B" * 2048)
    assert rotate_log_file_if_oversized(log_path, max_bytes=1024, backups=2) is True
    assert (tmp_path / "studio.log.1").read_bytes() == b"B" * 2048
    assert (tmp_path / "studio.log.2").read_bytes() == b"A" * 2048
