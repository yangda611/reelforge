"""Local CE lifecycle port implementation."""

from __future__ import annotations

import asyncio
import logging
import os

logger = logging.getLogger("novelvideo.ports.local.lifecycle")


def _drain_timeout_seconds() -> float:
    raw = os.environ.get("NOVELVIDEO_SHUTDOWN_DRAIN_TIMEOUT", "").strip()
    if not raw:
        return 10.0
    try:
        return max(0.0, float(raw))
    except ValueError:
        return 10.0


class NoOpLifecycle:
    async def on_startup(self, *, register_as_worker: bool = True) -> None:
        _ = register_as_worker
        try:
            from novelvideo.ports.registry import PortNotRegistered, get_port

            task_backend = get_port("task_backend")
        except PortNotRegistered:
            return None
        accept = getattr(task_backend, "accept_tasks", None)
        if callable(accept):
            accept()
        return None

    async def on_shutdown(self) -> None:
        drain_timeout = _drain_timeout_seconds()

        try:
            from novelvideo.ports.registry import PortNotRegistered, get_port

            task_backend = get_port("task_backend")
        except PortNotRegistered:
            task_backend = None

        shutdown_tasks = getattr(task_backend, "shutdown", None)
        if callable(shutdown_tasks):
            try:
                await shutdown_tasks(drain_timeout_seconds=drain_timeout)
            except Exception:
                logger.warning("Local task backend shutdown failed", exc_info=True)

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

        try:
            from novelvideo.task_backend.subprocesses import kill_all_tracked_processes

            await asyncio.to_thread(kill_all_tracked_processes)
        except Exception:
            logger.warning("Subprocess cleanup during shutdown failed", exc_info=True)
        return None
