"""Live WebSocket turn identities and reconnectable terminal status."""

import asyncio
import threading
import time
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass

from novelvideo.chat.store import ChatScope


_TERMINAL = {"completed", "failed", "cancelled"}
_RETENTION = 3600
_lock = threading.Lock()
_turns: dict[tuple[str, ChatScope, str], "LiveTurn"] = {}


@dataclass
class LiveTurn:
    turn_id: str
    scope: ChatScope
    loop: asyncio.AbstractEventLoop
    status: str = "running"
    error_code: str | None = None
    worker: asyncio.Task | None = None
    interrupt: Callable[[], Awaitable[None]] | None = None
    done: dict | None = None
    finished_at: float = 0

    def public(self) -> dict:
        result = {"turn_id": self.turn_id, "status": self.status}
        if self.status == "failed":
            result["error_code"] = self.error_code or "chat_turn_failed"
        return result


current_turn: ContextVar[LiveTurn | None] = ContextVar("current_chat_turn", default=None)


async def _stop(turn: LiveTurn) -> None:
    worker = turn.worker
    try:
        if turn.interrupt is not None:
            await asyncio.wait_for(turn.interrupt(), timeout=8)
    finally:
        if worker is not None and not worker.done():
            worker.cancel()


def _schedule_stop(turn: LiveTurn) -> None:
    async def stop() -> None:
        try:
            await _stop(turn)
        except Exception:
            # The exact worker is cancelled in _stop even if a runtime RPC fails.
            pass

    asyncio.create_task(stop())


def start(principal: str, scope: ChatScope, turn_id: str) -> LiveTurn | None:
    with _lock:
        cutoff = time.monotonic() - _RETENTION
        for key in [key for key, value in _turns.items() if 0 < value.finished_at < cutoff]:
            del _turns[key]
        key = (principal, scope, turn_id)
        if key in _turns:
            return None
        turn = LiveTurn(turn_id, scope, asyncio.get_running_loop())
        _turns[key] = turn
        return turn


def attach(turn: LiveTurn, worker: asyncio.Task) -> None:
    with _lock:
        turn.worker = worker
        if turn.status == "cancelling":
            worker.cancel()


def cancel(principal: str, scope: ChatScope, turn_id: str) -> str:
    with _lock:
        turn = _turns.get((principal, scope, turn_id))
        if turn is None:
            return "not_found"
        if turn.status == "cancelling":
            return "accepted"
        if turn.status in _TERMINAL:
            return "terminal"
        if turn.loop.is_closed():
            return "unavailable"
        turn.status = "cancelling"
        if turn.worker is not None:
            try:
                turn.loop.call_soon_threadsafe(_schedule_stop, turn)
            except RuntimeError:
                turn.status = "running"
                return "unavailable"
        return "accepted"


def finish(turn: LiveTurn, status: str, error_code: str | None = None) -> dict:
    with _lock:
        if turn.status not in _TERMINAL:
            turn.status = "cancelled" if turn.status == "cancelling" else status
            turn.error_code = error_code or turn.error_code
            turn.finished_at = time.monotonic()
            turn.worker = None
            turn.interrupt = None
        return turn.public()


def lookup(principal: str, scope: ChatScope, turn_id: str | None) -> dict | None:
    if turn_id is None:
        return None
    with _lock:
        turn = _turns.get((principal, scope, turn_id))
        if turn is None or (turn.finished_at and turn.finished_at < time.monotonic() - _RETENTION):
            return None
        return turn.public()


def clear() -> None:
    """Clear all in-memory turn status entries (used on shutdown and test isolation)."""
    with _lock:
        _turns.clear()
