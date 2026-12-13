"""Standalone ASGI app for the 2.0 REST API."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import tempfile
import threading
import time
from collections import Counter
from contextlib import suppress
from pathlib import Path

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from anyio import to_thread
from starlette.types import ASGIApp, Receive, Scope, Send

from novelvideo.api import OPENAPI_TAGS, api_router, register_verification_routes
from novelvideo.api.auth import get_api_user
from novelvideo.api.routes.files import preview_project_media_file
from novelvideo.gateway_errors import GatewayModelError
from novelvideo.ports.authz import AuthzError, authz_error_payload
from novelvideo.shared.billing_errors import (
    BILLING_RULE_NOT_CONFIGURED_MESSAGE,
    INSUFFICIENT_CREDITS_MESSAGE,
    BillingError,
    BillingRuleNotConfiguredError,
    InsufficientCreditsError,
    billing_error_payload,
    billing_rule_not_configured_payload,
    insufficient_credits_payload,
)
from novelvideo.shared.api_coverage import mount_api_coverage_middleware
from novelvideo.task_backend.limit_logging import log_task_limit_rejection
from novelvideo.task_backend.limits import (
    ChannelTaskLimitExceeded,
    GlobalLaneQueueLimitExceeded,
    ProjectTaskLimitExceeded,
    ProjectUserTaskLimitExceeded,
    UserTaskLimitExceeded,
)
from novelvideo.security.sandbox_wrap import evaluate_hermes_sandbox_status
from novelvideo.utils.error_redaction import (
    redact_query_string,
    redact_sensitive_text,
)
from novelvideo.utils.upload_safety import MAX_PROJECT_UPLOAD_BYTES, upload_limit_detail

_HTML_LOCAL_ASSET_REF_RE = re.compile(
    r"""(?i)\b(?:src|href)\s*=\s*["'](?:\./|/)?(assets/[^"'?#\s]+)["']"""
)


def _ensure_within_dist(dist_root: Path, rel_path: str) -> Path:
    clean_rel = str(rel_path or "").strip().lstrip("/")
    if not clean_rel:
        raise RuntimeError(f"Invalid DRAMACLAW_FRONTEND_DIST ({dist_root}): empty asset path")
    candidate = (dist_root / clean_rel).resolve()
    try:
        candidate.relative_to(dist_root)
    except ValueError as exc:
        raise RuntimeError(
            f"Invalid DRAMACLAW_FRONTEND_DIST ({dist_root}): asset escapes dist ({clean_rel})"
        ) from exc
    if not candidate.is_file():
        raise RuntimeError(
            f"Invalid DRAMACLAW_FRONTEND_DIST ({dist_root}): missing referenced asset {clean_rel}"
        )
    return candidate


def _validate_frontend_dist(dist_path: Path) -> Path:
    """Validate portable frontend dist directory integrity before mounting SPA."""
    if not dist_path.is_dir():
        raise RuntimeError(
            f"Invalid DRAMACLAW_FRONTEND_DIST ({dist_path}): directory does not exist"
        )
    dist_root = dist_path.resolve()
    index_html = dist_root / "index.html"
    if not index_html.is_file() or index_html.stat().st_size == 0:
        raise RuntimeError(
            f"Invalid DRAMACLAW_FRONTEND_DIST ({dist_path}): missing or empty index.html"
        )
    try:
        index_text = index_html.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise RuntimeError(
            f"Invalid DRAMACLAW_FRONTEND_DIST ({dist_path}): unreadable index.html"
        ) from exc
    if not index_text.strip():
        raise RuntimeError(
            f"Invalid DRAMACLAW_FRONTEND_DIST ({dist_path}): empty index.html"
        )

    assets_dir = dist_root / "assets"
    if not assets_dir.is_dir() or not any(p.is_file() for p in assets_dir.rglob("*")):
        raise RuntimeError(
            f"Invalid DRAMACLAW_FRONTEND_DIST ({dist_path}): missing or empty assets directory"
        )

    for match in _HTML_LOCAL_ASSET_REF_RE.finditer(index_text):
        _ensure_within_dist(dist_root, match.group(1))

    for manifest_rel in (".vite/manifest.json", "manifest.json", "asset-manifest.json"):
        manifest_path = dist_root / manifest_rel
        if not manifest_path.exists():
            continue
        if not manifest_path.is_file():
            raise RuntimeError(
                f"Invalid DRAMACLAW_FRONTEND_DIST ({dist_path}): {manifest_rel} is not a file"
            )
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError) as exc:
            raise RuntimeError(
                f"Invalid DRAMACLAW_FRONTEND_DIST ({dist_path}): corrupt {manifest_rel}"
            ) from exc
        if not isinstance(manifest, dict) or not manifest:
            raise RuntimeError(
                f"Invalid DRAMACLAW_FRONTEND_DIST ({dist_path}): invalid {manifest_rel} structure"
            )
        files_map = manifest.get("files") if isinstance(manifest.get("files"), dict) else None
        if files_map is not None:
            for target in files_map.values():
                if isinstance(target, str) and target.strip():
                    _ensure_within_dist(dist_root, target)
            continue
        for entry in manifest.values():
            if isinstance(entry, str) and entry.strip():
                _ensure_within_dist(dist_root, entry)
                continue
            if not isinstance(entry, dict):
                continue
            file_rel = entry.get("file")
            if isinstance(file_rel, str) and file_rel.strip():
                _ensure_within_dist(dist_root, file_rel)
            for list_key in ("css", "assets"):
                items = entry.get(list_key)
                if isinstance(items, list):
                    for item in items:
                        if isinstance(item, str) and item.strip():
                            _ensure_within_dist(dist_root, item)

    return dist_root

logger = logging.getLogger("novelvideo.api.app")

# Per durability plan §N: reject oversized request bodies before they
# reach a handler. 5 MB covers the largest legitimate freezone canvas
# (50k nodes × ~80 bytes JSON each) with comfortable headroom; anything
# bigger is almost certainly a runaway client / DoS attempt.
MAX_REQUEST_BODY_BYTES = 5 * 1024 * 1024
MAX_UPLOAD_REQUEST_BODY_BYTES = MAX_PROJECT_UPLOAD_BYTES
_RESOURCE_REQUEST_COUNTS: Counter[str] = Counter()
_RESOURCE_REQUEST_TOTAL = 0
_RESOURCE_REQUEST_LOCK = threading.Lock()


async def _resume_director_auto_best_effort(application: FastAPI) -> None:
    """Keep the additive Auto coordinator outside the core API startup boundary."""

    try:
        from novelvideo.chat.director_auto import (
            coordinator as director_auto_coordinator,
        )

        await director_auto_coordinator.resume()
    except Exception as exc:
        application.state.director_auto_available = False
        application.state.director_auto_startup_error = str(exc)
        logger.exception("Director Auto recovery failed (non-fatal)")
    else:
        application.state.director_auto_available = True
        application.state.director_auto_startup_error = ""


async def _resume_episode_autopilot_best_effort(application: FastAPI) -> None:
    """Resume active per-project two-stage autopilot runs after API restart."""

    try:
        from novelvideo.services.episode_autopilot import (
            episode_autopilot_coordinator,
        )

        await episode_autopilot_coordinator.resume_active_runs()
    except Exception as exc:
        application.state.episode_autopilot_available = False
        application.state.episode_autopilot_startup_error = str(exc)
        logger.exception("Episode Autopilot recovery failed (non-fatal)")
    else:
        application.state.episode_autopilot_available = True
        application.state.episode_autopilot_startup_error = ""


def _is_freezone_audio_voice_upload(request: Request) -> bool:
    return (
        request.method.upper() == "POST"
        and request.url.path.startswith("/api/v1/projects/")
        and request.url.path.endswith("/freezone/audio/voices")
    )


def _request_body_limit(request: Request) -> int:
    if _is_freezone_audio_voice_upload(request):
        return MAX_REQUEST_BODY_BYTES
    content_type = request.headers.get("content-type", "").lower()
    if (
        request.url.path.startswith("/api/v1/projects/")
        and content_type.split(";", 1)[0].strip() == "multipart/form-data"
    ):
        return MAX_UPLOAD_REQUEST_BODY_BYTES
    return MAX_REQUEST_BODY_BYTES


def _body_too_large(
    request: Request,
    limit: int,
    observed: int | None,
    *,
    declared: int | None = None,
) -> JSONResponse:
    if _is_freezone_audio_voice_upload(request):
        return JSONResponse(
            status_code=200,
            content={
                "ok": False,
                "error": "参考音频超过 5MB 上限，请压缩或裁剪后重新上传",
                "data": {
                    "code": "freezone_audio_voice_too_large",
                    "field": "file",
                    "limit": limit,
                    "got": observed if observed is not None else declared,
                },
            },
        )
    detail = upload_limit_detail("body", limit, observed)
    if (
        request.method in {"POST", "PUT", "PATCH"}
        and "/freezone/canvas" in request.url.path
        and request.headers.get("content-type", "").lower().startswith("application/json")
    ):
        detail.update(code="canvas_payload_too_large", limit=limit, got=observed)
    return JSONResponse({"detail": detail}, status_code=413)


class RequestBodyLimitMiddleware:
    """Read the bounded body before any route can publish an upload or other mutation."""

    chunk_size = 1024 * 1024

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope["path"].startswith("/api/"):
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        limit = _request_body_limit(request)
        try:
            declared = int(request.headers.get("content-length", ""))
        except ValueError:
            declared = 0
        if declared > limit:
            await _body_too_large(request, limit, None, declared=declared)(
                scope, receive, send
            )
            return

        first = await receive()
        if first["type"] == "http.disconnect":
            return
        size = len(first.get("body", b""))
        if size > limit:
            await _body_too_large(request, limit, size)(scope, receive, send)
            return
        if not first.get("more_body", False):
            async def replay_first():
                nonlocal first
                if first is not None:
                    message, first = first, None
                    return message
                return await receive()

            await self.app(scope, replay_first, send)
            return

        # Preflight fragmented bodies without accumulating them in memory. A
        # disconnected request never reaches the multipart parser or handler.
        with tempfile.SpooledTemporaryFile(max_size=self.chunk_size) as body:
            await to_thread.run_sync(body.write, first.get("body", b""))
            while True:
                message = await receive()
                if message["type"] == "http.disconnect":
                    return
                chunk = message.get("body", b"")
                size += len(chunk)
                if size > limit:
                    await _body_too_large(request, limit, size)(scope, receive, send)
                    return
                await to_thread.run_sync(body.write, chunk)
                if not message.get("more_body", False):
                    break
            await to_thread.run_sync(body.seek, 0)

            async def replay():
                nonlocal size
                if size < 0:
                    return await receive()
                chunk = await to_thread.run_sync(body.read, self.chunk_size)
                size -= len(chunk)
                more = size > 0
                if not more:
                    size = -1
                return {"type": "http.request", "body": chunk, "more_body": more}

            await self.app(scope, replay, send)


def _resource_request_key(path: str) -> str | None:
    if path.startswith("/api/v1/public-stories/") and "/media/" in path:
        return path
    if path.startswith("/static/"):
        return path

    if not path.startswith("/api/v1/projects/"):
        return None

    parts = path.split("/")
    if len(parts) >= 6 and parts[4] in {"media", "files"}:
        return path
    return None


def _record_resource_request(resource_key: str) -> tuple[int, int]:
    global _RESOURCE_REQUEST_TOTAL
    with _RESOURCE_REQUEST_LOCK:
        _RESOURCE_REQUEST_TOTAL += 1
        _RESOURCE_REQUEST_COUNTS[resource_key] += 1
        return _RESOURCE_REQUEST_TOTAL, _RESOURCE_REQUEST_COUNTS[resource_key]


def create_app() -> FastAPI:
    register_verification_routes()

    application = FastAPI(title="NovelVideo API", openapi_tags=OPENAPI_TAGS)
    mount_api_coverage_middleware(application)

    @application.exception_handler(ProjectTaskLimitExceeded)
    async def _project_task_limit_exceeded(
        request: Request,
        exc: ProjectTaskLimitExceeded,
    ) -> JSONResponse:
        _ = request
        log_task_limit_rejection(exc, limit_scope="project")
        return JSONResponse(
            status_code=429,
            content={
                "ok": False,
                "error": f"当前项目 {exc.queue_kind} 队列任务已满，请等待已有任务完成后再提交",
                "data": {
                    "project_id": exc.project_id,
                    "queue_kind": exc.queue_kind,
                    "limit": exc.limit,
                    "active": exc.active,
                    "limit_scope": "project",
                },
            },
        )

    @application.exception_handler(ProjectUserTaskLimitExceeded)
    async def _project_user_task_limit_exceeded(
        request: Request,
        exc: ProjectUserTaskLimitExceeded,
    ) -> JSONResponse:
        _ = request
        log_task_limit_rejection(exc, limit_scope="user")
        return JSONResponse(
            status_code=429,
            content={
                "ok": False,
                "error": (
                    f"你在当前项目 {exc.queue_kind} 队列任务已满，"
                    "请等待自己的任务完成后再提交"
                ),
                "data": {
                    "project_id": exc.project_id,
                    "requester_user_id": exc.requester_user_id,
                    "queue_kind": exc.queue_kind,
                    "limit": exc.limit,
                    "active": exc.active,
                    "limit_scope": "user",
                },
            },
        )

    @application.exception_handler(GlobalLaneQueueLimitExceeded)
    async def _global_lane_queue_limit_exceeded(
        request: Request,
        exc: GlobalLaneQueueLimitExceeded,
    ) -> JSONResponse:
        _ = request
        log_task_limit_rejection(exc, limit_scope="global_lane_queue")
        return JSONResponse(
            status_code=429,
            content={
                "ok": False,
                "error": f"当前节点 {exc.queue_kind} 队列已满，请稍后再提交",
                "data": {
                    "project_id": exc.project_id,
                    "queue_kind": exc.queue_kind,
                    "limit": exc.limit,
                    "queued": exc.queued,
                    "limit_scope": "global_lane_queue",
                },
            },
        )

    @application.exception_handler(ChannelTaskLimitExceeded)
    async def _channel_task_limit_exceeded(
        request: Request,
        exc: ChannelTaskLimitExceeded,
    ) -> JSONResponse:
        _ = request
        limit_scope = "platform" if exc.scope_kind == "platform" else "channel"
        log_task_limit_rejection(exc, limit_scope=limit_scope)
        if exc.scope_kind == "platform":
            # 共享池(``org_id is None``)拦下的是不归属任何渠道的请求,对他们
            # 说"渠道"没有对应概念;而池子是全平台共享的,"等待已有任务完成"
            # 也无从等起 —— 撞闸的人自己可能一个任务都没在跑。
            message = f"当前平台 {exc.queue_kind} 队列任务已满，请稍后再试"
        else:
            message = (
                f"当前渠道 {exc.queue_kind} 队列任务已满，请等待已有任务完成后再提交"
            )
        return JSONResponse(
            status_code=429,
            content={
                "ok": False,
                "error": message,
                "data": {
                    "scope_kind": exc.scope_kind,
                    "org_id": exc.org_id,
                    "queue_kind": exc.queue_kind,
                    "limit": exc.limit,
                    "active": exc.active,
                    "limit_scope": limit_scope,
                },
            },
        )

    @application.exception_handler(UserTaskLimitExceeded)
    async def _user_task_limit_exceeded(
        request: Request,
        exc: UserTaskLimitExceeded,
    ) -> JSONResponse:
        _ = request
        log_task_limit_rejection(exc, limit_scope="user")
        return JSONResponse(
            status_code=429,
            content={
                "ok": False,
                "error": (
                    f"你在 {exc.queue_kind} 队列的在途任务已满，"
                    "请等待自己的任务完成后再提交"
                ),
                "data": {
                    "requester_user_id": exc.requester_user_id,
                    "queue_kind": exc.queue_kind,
                    "limit": exc.limit,
                    "active": exc.active,
                    "limit_scope": "user",
                },
            },
        )

    @application.exception_handler(InsufficientCreditsError)
    async def _insufficient_credits(
        request: Request,
        exc: InsufficientCreditsError,
    ) -> JSONResponse:
        _ = request
        payload = insufficient_credits_payload(exc)
        return JSONResponse(
            status_code=402,
            content={
                "ok": False,
                "error": INSUFFICIENT_CREDITS_MESSAGE,
                "data": payload,
            },
        )

    @application.exception_handler(BillingRuleNotConfiguredError)
    async def _billing_rule_not_configured(
        request: Request,
        exc: BillingRuleNotConfiguredError,
    ) -> JSONResponse:
        _ = request
        return JSONResponse(
            status_code=409,
            content={
                "ok": False,
                "error": BILLING_RULE_NOT_CONFIGURED_MESSAGE,
                "data": billing_rule_not_configured_payload(exc),
            },
        )

    @application.exception_handler(BillingError)
    async def _billing_error(
        request: Request,
        exc: BillingError,
    ) -> JSONResponse:
        _ = request
        return JSONResponse(
            status_code=exc.http_status,
            content={
                "ok": False,
                "error": exc.user_message,
                "data": billing_error_payload(exc),
            },
        )

    @application.exception_handler(AuthzError)
    async def _authz_error(
        request: Request,
        exc: AuthzError,
    ) -> JSONResponse:
        # Without this handler the denial escaped to Starlette's
        # ServerErrorMiddleware, which answers text/plain 500 — no machine code
        # for the frontend and, because nothing on this path logged, no trace
        # for whoever triages it.
        logger.warning(
            "organization authorization denied: code=%s status=%s method=%s path=%s",
            exc.code,
            exc.http_status,
            request.method,
            request.url.path,
        )
        return JSONResponse(
            status_code=exc.http_status,
            content={
                "ok": False,
                "error": exc.user_message,
                "data": authz_error_payload(exc),
            },
        )

    @application.exception_handler(GatewayModelError)
    async def _gateway_model_error(
        request: Request,
        exc: GatewayModelError,
    ) -> JSONResponse:
        # Without this handler a gateway refusal (unknown model, bad key,
        # unreachable host) escaped to Starlette's ServerErrorMiddleware,
        # which answers a bare text/plain 500 — the user saw only
        # "Internal Server Error" while the real cause sat in the server
        # log. The structured body names the model and the gateway's own
        # message so the UI can show a useful Toast.
        logger.warning(
            "model gateway error: model=%s gateway_status=%s method=%s path=%s",
            exc.model,
            exc.gateway_status,
            request.method,
            request.url.path,
        )
        return JSONResponse(
            status_code=502,
            content={
                "ok": False,
                "error": redact_sensitive_text(exc),
                "code": "gateway_model_error",
                "model": exc.model,
                "gatewayStatus": exc.gateway_status,
                "gatewayMessage": redact_sensitive_text(exc.gateway_message),
            },
        )

    application.state.draining = False

    @application.middleware("http")
    async def _reject_during_drain(request: Request, call_next):
        if getattr(application.state, "draining", False) and request.url.path.startswith("/api/"):
            return JSONResponse(
                status_code=503,
                content={
                    "ok": False,
                    "error": "Service is shutting down",
                    "detail": {"code": "service_draining"},
                },
            )
        return await call_next(request)

    @application.middleware("http")
    async def _log_resource_requests(request: Request, call_next):
        resource_key = _resource_request_key(request.url.path)
        if resource_key is None:
            return await call_next(request)

        started_at = time.perf_counter()
        response = await call_next(request)
        duration_ms = (time.perf_counter() - started_at) * 1000
        total_count, same_resource_count = _record_resource_request(resource_key)

        query = redact_query_string(request.url.query)
        range_header = request.headers.get("range", "")
        content_length = response.headers.get("content-length", "")
        content_type = response.headers.get("content-type", "")
        logger.info(
            "resource request total=%s same_resource=%s method=%s status=%s "
            "duration_ms=%.1f path=%s query=%s range=%s bytes=%s content_type=%s",
            total_count,
            same_resource_count,
            request.method,
            response.status_code,
            duration_ms,
            resource_key,
            query or "-",
            range_header or "-",
            content_length or "-",
            content_type or "-",
        )
        return response

    @application.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @application.get("/readyz")
    async def readyz():
        sandbox_status = evaluate_hermes_sandbox_status()
        if getattr(application.state, "draining", False):
            return JSONResponse(
                status_code=503,
                content={"status": "draining", "hermes_sandbox": sandbox_status},
            )
        if not sandbox_status["ready"]:
            return JSONResponse(
                status_code=503,
                content={"status": "not_ready", "hermes_sandbox": sandbox_status},
            )
        return {"status": "ok", "hermes_sandbox": sandbox_status}

    @application.on_event("startup")
    async def startup() -> None:
        application.state.draining = False
        try:
            from novelvideo.ports.registry import ensure_bootstrap, get_port

            ensure_bootstrap()
            await get_port("lifecycle").on_startup(register_as_worker=True)

            from novelvideo.sqlite_pragmas import litestream_enabled

            if litestream_enabled():
                from novelvideo.backup.wal_migrator import migrate_state_tree
                from novelvideo.config import STATE_DIR

                try:
                    await asyncio.to_thread(migrate_state_tree, Path(STATE_DIR))
                except Exception:
                    logger.exception("WAL migration sweep failed (non-fatal)")

            from novelvideo.official_media_catalog_remote import (
                run_official_media_catalog_updater,
            )
            from novelvideo.shared.runtime_env import is_ce_effective

            if is_ce_effective():
                from novelvideo.ports import get_task_backend

                task_backend = get_task_backend()
                if callable(getattr(task_backend, "recover_pending", None)):
                    application.state.inline_delivery_recovery = asyncio.create_task(
                        task_backend.recover_pending(), name="inline-task-delivery-recovery",
                    )
                application.state.official_media_catalog_updater = (
                    asyncio.create_task(
                        run_official_media_catalog_updater(),
                        name="official-media-catalog-updater",
                    )
                )

        except Exception:
            logger.exception("API startup failed while connecting to control-plane")
            raise

        await _resume_director_auto_best_effort(application)
        await _resume_episode_autopilot_best_effort(application)

        from novelvideo.api.workflow_reads import observe_workflow_event_loop

        application.state.workflow_event_loop_observer = asyncio.create_task(
            observe_workflow_event_loop(), name="workflow-event-loop-observer"
        )

    @application.on_event("shutdown")
    async def shutdown() -> None:
        from novelvideo.ports.registry import PortNotRegistered, get_port

        application.state.draining = True

        observer = getattr(application.state, "workflow_event_loop_observer", None)
        if observer is not None:
            observer.cancel()
            with suppress(asyncio.CancelledError):
                await observer

        from novelvideo.api.workflow_reads import shutdown_workflow_reads

        await shutdown_workflow_reads()

        updater = getattr(application.state, "official_media_catalog_updater", None)
        if updater is not None:
            updater.cancel()
            with suppress(asyncio.CancelledError):
                await updater

        recovery = getattr(application.state, "inline_delivery_recovery", None)
        if recovery is not None:
            recovery.cancel()
            with suppress(asyncio.CancelledError):
                await recovery

        from novelvideo.chat.director_auto import coordinator as director_auto_coordinator

        await director_auto_coordinator.shutdown()

        from novelvideo.services.episode_autopilot import (
            episode_autopilot_coordinator,
        )

        await episode_autopilot_coordinator.shutdown()

        try:
            lifecycle = get_port("lifecycle")
        except PortNotRegistered:
            lifecycle = None
        if lifecycle is not None:
            await lifecycle.on_shutdown()

        # Idempotent safety net when a non-local lifecycle port is registered.
        try:
            from novelvideo.chat.hermes_pool import pool as hermes_pool

            await hermes_pool.close_all()
        except Exception:
            logger.warning("Hermes pool shutdown failed", exc_info=True)

        try:
            from novelvideo.freezone.studio import shutdown_owned_studio

            await shutdown_owned_studio()
        except Exception:
            logger.warning("Owned OpenFilm Studio shutdown failed", exc_info=True)

    application.include_router(api_router)

    @application.head("/static/projects/{project}/{file_path:path}", include_in_schema=False)
    @application.get(
        "/static/projects/{project}/{file_path:path}", include_in_schema=False
    )
    async def static_project_media(
        project: str,
        file_path: str,
        request: Request,
        st_thumb: str | None = None,
        user: dict = Depends(get_api_user),
    ):
        return await preview_project_media_file(
            project, file_path, user, st_thumb=st_thumb, request=request
        )

    @application.get("/static/{legacy_path:path}", include_in_schema=False)
    async def legacy_static_media(legacy_path: str):
        _ = legacy_path
        return PlainTextResponse(
            "legacy static path; use /static/projects/<project_id>/...\n",
            status_code=410,
        )

    # 原生/便携部署(无 nginx)时由后端直接伺服 SPA:设 DRAMACLAW_FRONTEND_DIST
    # 指向前端构建产物目录才挂载;Docker/EE 路径不设该变量,行为不变。
    # 挂在所有路由之后,/api、/healthz、/static 仍然优先命中。
    frontend_dist = os.environ.get("DRAMACLAW_FRONTEND_DIST", "").strip()
    if frontend_dist:
        validated_dist = _validate_frontend_dist(Path(frontend_dist))
        from fastapi.staticfiles import StaticFiles
        from starlette.exceptions import HTTPException as _StarletteHTTPException

        class _SpaStaticFiles(StaticFiles):
            """SPA fallback: unknown extensionless paths serve index.html.

            StaticFiles 未命中时 raise HTTPException(404)(仅 dist 含 404.html
            时才返回 404 响应),回落必须捕获异常;带扩展名的缺失资产照常 404。

            同时显式声明缓存策略:外壳 HTML 必须每次回源校验,否则桌面端
            自动升级后浏览器会继续用缓存里的旧 index.html,而它引用的
            哈希资产已被新版本替换 —— 入口 JS 404,窗口只剩底色(黑屏)。
            构建产物 /assets/ 带内容哈希,可以长期 immutable。
            """

            SHELL_CACHE_CONTROL = "no-cache"
            ASSET_CACHE_CONTROL = "public, max-age=31536000, immutable"
            # 长期缓存只给真实内容;跳转/错误响应一旦被 immutable 固化,
            # URL 不变就再也刷不掉。
            ASSET_ERROR_CACHE_CONTROL = "no-store"
            _CACHEABLE_ASSET_STATUSES = frozenset({200, 206, 304})

            @classmethod
            def _with_cache_control(cls, response, request_path: str):
                # StaticFiles hands us an OS-normalized path ("assets\app.js" on
                # Windows), so compare on a POSIX separator.
                clean_path = str(request_path or "").replace("\\", "/").lstrip("/")
                if clean_path.startswith("assets/"):
                    if response.status_code in cls._CACHEABLE_ASSET_STATUSES:
                        cache_control = cls.ASSET_CACHE_CONTROL
                    else:
                        cache_control = cls.ASSET_ERROR_CACHE_CONTROL
                    response.headers.setdefault("Cache-Control", cache_control)
                else:
                    response.headers.setdefault("Cache-Control", cls.SHELL_CACHE_CONTROL)
                return response

            async def get_response(self, path: str, scope):  # type: ignore[override]
                try:
                    response = await super().get_response(path, scope)
                except _StarletteHTTPException as exc:
                    if exc.status_code == 404 and "." not in Path(path).name:
                        response = await super().get_response("index.html", scope)
                        return self._with_cache_control(response, "index.html")
                    raise
                return self._with_cache_control(response, path)

        application.mount(
            "/", _SpaStaticFiles(directory=str(validated_dist), html=True), name="spa"
        )

    application.add_middleware(RequestBodyLimitMiddleware)
    return application


app = create_app()
