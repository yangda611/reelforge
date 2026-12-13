"""Environment bootstrap helpers."""

from __future__ import annotations

import os
import threading
from pathlib import Path

from dotenv import find_dotenv, load_dotenv
from dotenv.main import DotEnv

_DOTENV_CACHE_LOCK = threading.Lock()
_DOTENV_PARSE_CACHE: dict[tuple[str, int, int], dict[str, str | None]] = {}
_MAX_DOTENV_CACHE_ENTRIES = 64


def _load_dotenv_cached(path: Path) -> None:
    try:
        resolved = path.resolve()
        stat = resolved.stat()
    except OSError:
        return
    if not resolved.is_file():
        return
    cache_key = (str(resolved), stat.st_mtime_ns, stat.st_size)
    with _DOTENV_CACHE_LOCK:
        values = _DOTENV_PARSE_CACHE.get(cache_key)
    if values is None:
        parsed = DotEnv(
            dotenv_path=resolved,
            verbose=False,
            override=False,
            interpolate=True,
            encoding="utf-8",
        ).dict()
        values = dict(parsed)
        with _DOTENV_CACHE_LOCK:
            if len(_DOTENV_PARSE_CACHE) >= _MAX_DOTENV_CACHE_ENTRIES:
                _DOTENV_PARSE_CACHE.clear()
            _DOTENV_PARSE_CACHE[cache_key] = values
    for key, value in values.items():
        if value is not None and key not in os.environ:
            os.environ[key] = value


def load_project_dotenv(*, override: bool = False) -> None:
    """Load repo-level and cwd-level ``.env`` files.

    Runtime environment variables keep priority by default. This keeps local
    development convenient without making production depend on a dotenv file.
    """
    project_env = Path(__file__).resolve().parents[2] / ".env"
    if override:
        load_dotenv(project_env, override=True)
        load_dotenv(override=True)
        return

    seen: set[Path] = set()
    candidates: list[Path] = [project_env]
    cwd_env_str = find_dotenv(usecwd=True)
    if cwd_env_str:
        candidates.append(Path(cwd_env_str))
    for candidate in candidates:
        try:
            resolved = candidate.resolve()
        except OSError:
            continue
        if resolved in seen:
            continue
        seen.add(resolved)
        _load_dotenv_cached(resolved)
