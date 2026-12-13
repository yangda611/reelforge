"""Local CE task and cancellation port implementations."""

from __future__ import annotations

import asyncio
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from functools import partial
import logging
import random
import threading
import time
from typing import Any

from novelvideo.authz_retry import retry_authz_read
from novelvideo.ports import get_cancellation_store
from novelvideo.ports.authz import AuthzError, detach_authz_error
from novelvideo.ports.tasks import QueuedTask, cancel_key, display_metadata_for_task
from novelvideo.project_context import require_project_home_node
from novelvideo.task_backend.envelope import (
    InvalidTaskEnvelope,
    TaskAuthorityFault,
    TaskAuthorityUnavailable,
)
from novelvideo.task_backend.limits import (
    GlobalLaneQueueLimitExceeded,
    global_lane_concurrency,
    global_lane_queue_limit,
    project_lane_effective_active_limit,
)
from novelvideo.task_backend.queues import QUEUE_KINDS, normalize_queue_kind
from novelvideo.task_backend.run_core import run_project_task_core_sync
from novelvideo.task_backend.subprocesses import (
    kill_all_tracked_processes,
    kill_task_processes,
)
from novelvideo.task_state import ACTIVE_PROJECT_TASK_STATUSES, get_task_manager
from novelvideo.i18n_message import lmsg

logger = logging.getLogger(__name__)

_AUTHZ_RETRY_MAX_RETRIES = 5
_AUTHZ_RETRY_BASE_DELAY = 2.0
_AUTHZ_RETRY_CAP_DELAY = 60.0
_AUTHZ_RETRY_SLEEP = asyncio.sleep
_AUTHZ_RETRY_RANDOM = random.random


@dataclass
class _InlineLaneJob:
    envelope: dict[str, Any]
    ctx: Any
    manager: Any
    run_task_id: str
    metadata: dict[str, Any]

    @property
    def project_id(self) -> str:
        return str(self.envelope.get("project_id") or "")


@dataclass
class _InlineLane:
    name: str
    concurrency: int
    queue_limit: int
    executor: ThreadPoolExecutor
    queued: deque[_InlineLaneJob] = field(default_factory=deque)
    active: int = 0
    last_started_project_id: str | None = None
    executor_shutdown: bool = False


class InlineTaskBackend:
    def __init__(self, *, producer=None, consumer=None) -> None:
        self._producer = producer
        self._consumer = consumer
        self._accepting_tasks = True
        self._background_tasks: set[asyncio.Task] = set()
        self._active_jobs: dict[asyncio.Task, _InlineLaneJob] = {}
        self._lanes: dict[str, _InlineLane] = {
            lane: _InlineLane(
                name=lane,
                concurrency=global_lane_concurrency(lane),
                queue_limit=global_lane_queue_limit(lane),
                executor=ThreadPoolExecutor(
                    max_workers=global_lane_concurrency(lane),
                    thread_name_prefix=f"inline-{lane}",
                ),
            )
            for lane in sorted(QUEUE_KINDS)
        }

    def accept_tasks(self) -> None:
        """Re-enable task acceptance and lazily rebuild executors after a shutdown."""
        self._accepting_tasks = True
        for lane in self._lanes.values():
            if lane.executor_shutdown:
                lane.executor = ThreadPoolExecutor(
                    max_workers=lane.concurrency,
                    thread_name_prefix=f"inline-{lane.name}",
                )
                lane.executor_shutdown = False

    async def shutdown(self, *, drain_timeout_seconds: float = 10.0) -> dict[str, int]:
        """Stop accepting new jobs, drain in-flight tasks up to timeout, then cancel and reap."""
        self._accepting_tasks = False
        cancelled_queued = 0
        for lane in self._lanes.values():
            while lane.queued:
                job = lane.queued.popleft()
                cancelled_queued += 1
                job.manager.fail_task_for_project(
                    job.ctx,
                    str(job.envelope.get("task_type") or ""),
                    int(job.envelope.get("episode") or 0),
                    beat_num=job.envelope.get("beat_num"),
                    scope=job.envelope.get("scope"),
                    error="Inline worker stopped during shutdown",
                    expected_task_id=job.run_task_id,
                    metadata={"error_code": "TASK_WORKER_STOPPED"},
                    lease_generation=job.metadata.get("lease_generation"),
                )

        pending = list(self._background_tasks)
        drained = 0
        cancelled_active = 0
        if pending:
            timeout = max(0.0, float(drain_timeout_seconds))
            done, still_running = await asyncio.wait(pending, timeout=timeout)
            drained = len(done)
            if still_running:
                cancel_store = get_cancellation_store()
                for task in still_running:
                    job = self._active_jobs.get(task)
                    if job is not None:
                        await cancel_store.request_cancel(
                            project_id=job.project_id,
                            task_type=str(job.envelope.get("task_type") or ""),
                            episode=int(job.envelope.get("episode") or 0),
                            task_id=job.run_task_id,
                            beat_num=job.envelope.get("beat_num"),
                            scope=job.envelope.get("scope"),
                        )
                        await asyncio.get_running_loop().run_in_executor(
                            None, kill_task_processes, job.run_task_id
                        )
                    task.cancel()
                    cancelled_active += 1
                await asyncio.wait(still_running, timeout=2.0)

        reaped_processes = await asyncio.get_running_loop().run_in_executor(
            None, kill_all_tracked_processes
        )
        for lane in self._lanes.values():
            if not lane.executor_shutdown:
                lane.executor.shutdown(wait=False, cancel_futures=True)
                lane.executor_shutdown = True
        return {
            "cancelled_queued": cancelled_queued,
            "drained": drained,
            "cancelled_active": cancelled_active,
            "reaped_processes": reaped_processes,
        }

    async def enqueue_project_task(
        self,
        ctx,
        *,
        task_type: str,
        product_surface: str,
        queue_kind: str = "default",
        episode: int = 0,
        beat_num: int | None = None,
        scope: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> QueuedTask:
        if not self._accepting_tasks:
            raise RuntimeError("Inline task backend is shutting down")
        require_project_home_node(ctx, operation="enqueue project task")
        manager = get_task_manager()
        payload = payload or {}
        lane_name = normalize_queue_kind(queue_kind)
        metadata = {
            "backend": "inline",
            "queue_kind": lane_name,
            "project_id": ctx.project_id,
            "product_surface": product_surface,
            **display_metadata_for_task(task_type, payload),
        }
        project_lane_limit = project_lane_effective_active_limit(
            lane_name,
            eligible_user_count=1,
        )
        state, reserved = manager.reserve_task_for_project(
            ctx,
            task_type,
            episode,
            beat_num=beat_num,
            scope=scope,
            metadata=metadata,
            queue_kind=lane_name,
            project_lane_limit=project_lane_limit,
            inline_delivery=(product_surface, payload),
        )
        if not reserved and state.status in ACTIVE_PROJECT_TASK_STATUSES:
            existing_metadata = state.metadata or {}
            return QueuedTask(
                task_state=state,
                backend=str(existing_metadata.get("backend") or "inline"),
                queue=None,
                celery_id=None,
            )

        return await self._deliver_reserved(ctx, manager, state, product_surface, payload)

    async def _deliver_reserved(self, ctx, manager, state, product_surface, payload):
        metadata = {**(state.metadata or {}), "product_surface": product_surface}
        task_type, episode, scope, beat_num = state.task_type, state.episode, state.scope, state.beat_num
        lane_name = state.queue_kind
        generation = int(metadata["lease_generation"])
        envelope = {
            "project_id": ctx.project_id,
            "requester_user_id": ctx.requester_user_id,
            "task_type": task_type,
            "episode": episode,
            "beat_num": beat_num,
            "scope": scope,
            "queue_kind": lane_name,
            "payload": payload,
        }
        if self._producer is not None:
            authz_failure: AuthzError | None = None
            envelope_failed = False
            try:
                signed = await self._producer.sign_top_level(
                    user_id=ctx.requester_user_id,
                    root_task_id=state.task_id,
                    task_type=task_type,
                    project_id=ctx.project_id,
                    payload={
                        "episode": episode,
                        "beat_num": beat_num,
                        "scope": scope,
                        "queue_kind": lane_name,
                        "payload": payload,
                    },
                )
            except asyncio.CancelledError:
                manager.release_inline_delivery(ctx, state.task_id, generation)
                raise
            except AuthzError as exc:
                authz_failure = exc
                signed = None
            except Exception:
                envelope_failed = True
                signed = None
            if authz_failure is not None or envelope_failed or signed is None:
                safe_code = (
                    authz_failure.code
                    if authz_failure is not None
                    else "TASK_ENVELOPE_INVALID"
                )
                manager.fail_task_for_project(
                    ctx,
                    task_type,
                    episode,
                    beat_num=beat_num,
                    scope=scope,
                    error=(
                        str(authz_failure)
                        if authz_failure is not None
                        else "invalid task envelope"
                    ),
                    metadata={"error_code": safe_code},
                    expected_task_id=state.task_id,
                    lease_generation=generation,
                )
                if authz_failure is not None:
                    raise detach_authz_error(authz_failure) from None
                raise InvalidTaskEnvelope from None
            envelope["task_envelope_v2"] = signed.to_dict()
        try:
            self._submit_lane_job(
                _InlineLaneJob(
                    envelope=envelope,
                    ctx=ctx,
                    manager=manager,
                    run_task_id=state.task_id,
                    metadata=metadata,
                )
            )
        except BaseException:
            manager.fail_task_for_project(
                ctx, task_type, episode, beat_num=beat_num, scope=scope,
                error="Inline task could not be scheduled",
                metadata={"error_code": "TASK_DELIVERY_FAILED"},
                expected_task_id=state.task_id,
                lease_generation=generation,
            )
            raise
        manager.mark_task_enqueued_for_project(
            ctx,
            task_type,
            episode,
            beat_num=beat_num,
            scope=scope,
            metadata=metadata,
            expected_task_id=state.task_id,
            lease_generation=generation,
        )
        return QueuedTask(task_state=state, backend="inline")

    async def recover_pending(self) -> None:
        from novelvideo.ports import get_project_registry
        from novelvideo.project_context import resolve_project_context

        registry = get_project_registry()
        while True:
            try:
                projects = await registry.list_accessible_projects([("user", "local")])
                manager = get_task_manager()
                for project in projects:
                    if project.status != "active":
                        continue
                    ctx = await resolve_project_context(
                        user={"id": "local", "username": project.owner_username},
                        project_id=project.id, required_role="editor",
                    )
                    deliveries = await asyncio.to_thread(manager.recover_inline_deliveries, ctx)
                    for state, surface, payload in deliveries:
                        try:
                            await self._deliver_reserved(ctx, manager, state, surface, payload)
                        except Exception:
                            logger.warning("Inline delivery reconciliation failed for task %s", state.task_id, exc_info=True)
            except Exception:
                logger.warning("Inline delivery reconciliation scan failed", exc_info=True)
            await asyncio.sleep(15)

    def lane_snapshot(self) -> dict[str, dict[str, int]]:
        return {
            name: {
                "active": lane.active,
                "queued": len(lane.queued),
                "concurrency": lane.concurrency,
            }
            for name, lane in sorted(self._lanes.items())
        }

    def _submit_lane_job(self, job: _InlineLaneJob) -> None:
        lane = self._lanes[normalize_queue_kind(job.envelope.get("queue_kind"))]
        if lane.active < lane.concurrency:
            self._start_lane_job(lane, job)
            return
        if len(lane.queued) >= lane.queue_limit:
            job.manager.fail_task_for_project(
                job.ctx,
                str(job.envelope["task_type"]),
                int(job.envelope.get("episode") or 0),
                beat_num=job.envelope.get("beat_num"),
                scope=job.envelope.get("scope"),
                error=f"{lane.name} lane queue is full",
                metadata=job.metadata,
                expected_task_id=job.run_task_id,
                lease_generation=job.metadata.get("lease_generation"),
            )
            raise GlobalLaneQueueLimitExceeded(
                project_id=job.project_id,
                queue_kind=lane.name,
                limit=lane.queue_limit,
                queued=len(lane.queued),
            )
        lane.queued.append(job)

    def _start_lane_job(self, lane: _InlineLane, job: _InlineLaneJob) -> None:
        lane.active += 1
        lane.last_started_project_id = job.project_id
        task = asyncio.create_task(self._run_inline(lane, job))
        self._background_tasks.add(task)
        self._active_jobs[task] = job
        task.add_done_callback(
            lambda done: self._on_background_task_done(done, lane.name, job)
        )

    def _pop_next_lane_job(self, lane: _InlineLane) -> _InlineLaneJob | None:
        if not lane.queued:
            return None
        if len(lane.queued) == 1:
            return lane.queued.popleft()
        for index, job in enumerate(lane.queued):
            if job.project_id != lane.last_started_project_id:
                del lane.queued[index]
                return job
        return lane.queued.popleft()

    def _drain_lane(self, lane_name: str) -> None:
        lane = self._lanes[lane_name]
        while lane.active < lane.concurrency:
            job = self._pop_next_lane_job(lane)
            if job is None:
                return
            self._start_lane_job(lane, job)

    def _remove_queued_task(self, task_id: str) -> bool:
        for lane in self._lanes.values():
            for index, job in enumerate(lane.queued):
                if job.run_task_id == task_id:
                    del lane.queued[index]
                    return True
        return False

    async def _run_inline(
        self,
        lane: _InlineLane,
        job: _InlineLaneJob,
    ) -> None:
        consumer_failure: (
            InvalidTaskEnvelope | TaskAuthorityUnavailable | TaskAuthorityFault | None
        ) = None
        verified = None
        if self._consumer is None:
            consumer_failure = InvalidTaskEnvelope()
        else:
            try:
                verified = await retry_authz_read(
                    lambda: self._consumer.consume(
                        job.envelope,
                        expected_root_task_id=job.run_task_id,
                    ),
                    max_retries=_AUTHZ_RETRY_MAX_RETRIES,
                    base_delay=_AUTHZ_RETRY_BASE_DELAY,
                    cap_delay=_AUTHZ_RETRY_CAP_DELAY,
                    sleep=_AUTHZ_RETRY_SLEEP,
                    random=_AUTHZ_RETRY_RANDOM,
                    call_site="inline_task_consumer",
                    retryable_error_types=(TaskAuthorityUnavailable,),
                )
            except (
                InvalidTaskEnvelope,
                TaskAuthorityUnavailable,
                TaskAuthorityFault,
            ) as exc:
                consumer_failure = exc
        if consumer_failure is not None:
            job.manager.fail_task_for_project(
                job.ctx,
                str(job.envelope.get("task_type") or ""),
                int(job.envelope.get("episode") or 0),
                beat_num=job.envelope.get("beat_num"),
                scope=job.envelope.get("scope"),
                error=str(consumer_failure),
                metadata={"error_code": consumer_failure.code},
                expected_task_id=job.run_task_id,
                lease_generation=job.metadata.get("lease_generation"),
            )
            return

        loop = asyncio.get_running_loop()
        await loop.run_in_executor(
            lane.executor,
            partial(
                run_project_task_core_sync,
                verified,
                job.ctx,
                job.manager,
                run_task_id=job.run_task_id,
                metadata=job.metadata,
            ),
        )

    def _on_background_task_done(self, task: asyncio.Task, lane_name: str, job: _InlineLaneJob) -> None:
        self._background_tasks.discard(task)
        self._active_jobs.pop(task, None)
        lane = self._lanes[lane_name]
        lane.active = max(lane.active - 1, 0)
        exc = None if task.cancelled() else task.exception()
        try:
            if exc is not None:
                logger.error("Inline project task background runner failed",
                             exc_info=(type(exc), exc, exc.__traceback__))
            if exc is not None or task.cancelled():
                job.manager.fail_task_for_project(
                    job.ctx, str(job.envelope["task_type"]), int(job.envelope.get("episode") or 0),
                    beat_num=job.envelope.get("beat_num"), scope=job.envelope.get("scope"),
                    error="Inline worker stopped", expected_task_id=job.run_task_id,
                    metadata={"error_code": "TASK_WORKER_STOPPED"},
                    lease_generation=job.metadata.get("lease_generation"),
                )
        finally:
            if self._accepting_tasks:
                self._drain_lane(lane_name)

    async def cancel_project_task(
        self,
        ctx,
        task_state,
        *,
        force: bool = False,
        acknowledge_no_refund: bool = False,
    ) -> dict:
        del force, acknowledge_no_refund
        won = get_task_manager().update_progress_for_project(
            ctx, task_state.task_type, task_state.episode, beat_num=task_state.beat_num,
            scope=task_state.scope, current_task=lmsg("tasks.progress.cancelled", "任务已取消"),
            status="cancelled", expected_task_id=task_state.task_id,
        )
        if not won:
            return {"ok": False, "error": "Task is already terminal or was replaced", "status": task_state.status}
        await get_cancellation_store().request_cancel(
            project_id=ctx.project_id,
            task_type=task_state.task_type,
            episode=task_state.episode,
            task_id=task_state.task_id,
            beat_num=task_state.beat_num,
            scope=task_state.scope,
        )
        self._remove_queued_task(task_state.task_id)
        # taskkill/killpg 是阻塞调用(Windows 上可达秒级),不得占事件循环
        await asyncio.get_running_loop().run_in_executor(
            None, kill_task_processes, task_state.task_id
        )
        return {
            "ok": True,
            "status": "cancelled",
            "refund_eligible": True,
            "refund_status": "not_applicable",
        }


class InMemoryCancellationStore:
    def __init__(self) -> None:
        self._keys: dict[str, float] = {}
        self._lock = threading.Lock()

    async def request_cancel(
        self,
        *,
        project_id: str,
        task_type: str,
        episode: int,
        task_id: str,
        beat_num: int | None = None,
        scope: str | None = None,
        ttl_seconds: int = 86_400,
    ) -> None:
        key = cancel_key(
            project_id=project_id,
            task_type=task_type,
            episode=episode,
            task_id=task_id,
            beat_num=beat_num,
            scope=scope,
        )
        with self._lock:
            self._keys[key] = time.time() + max(int(ttl_seconds), 0)

    async def is_cancel_requested(
        self,
        *,
        project_id: str,
        task_type: str,
        episode: int,
        task_id: str,
        beat_num: int | None = None,
        scope: str | None = None,
    ) -> bool:
        key = cancel_key(
            project_id=project_id,
            task_type=task_type,
            episode=episode,
            task_id=task_id,
            beat_num=beat_num,
            scope=scope,
        )
        with self._lock:
            expires_at = self._keys.get(key)
            if expires_at is None:
                return False
            if expires_at <= time.time():
                self._keys.pop(key, None)
                return False
            return True
