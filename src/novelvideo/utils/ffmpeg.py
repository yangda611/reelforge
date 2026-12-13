"""Resolve FFmpeg/FFprobe consistently and escape filtergraph paths."""

from __future__ import annotations

import os
import shutil
from pathlib import Path


def _configured_tool_path(tool: str, settings: dict[str, str] | os._Environ[str]) -> str:
    configured = settings.get(f"{tool.upper()}_PATH", "").strip()
    if configured:
        return configured
    if settings is os.environ and tool == "ffmpeg":
        from novelvideo import config

        fallback = str(getattr(config, "FFMPEG_PATH", "") or "").strip()
        if fallback and fallback != "ffmpeg":
            return fallback
    return ""


def _resolve_candidate(candidate: str, *, path: str | None) -> str | None:
    if not candidate:
        return None
    resolved = (
        shutil.which(candidate) if path is None else shutil.which(candidate, path=path)
    )
    if resolved:
        return resolved
    expanded = Path(candidate).expanduser()
    if expanded.is_file():
        return str(expanded)
    return None


def resolve_media_tool(tool: str, *, env: dict[str, str] | None = None) -> str:
    settings = os.environ if env is None else env
    configured = _configured_tool_path(tool, settings)
    path = settings.get("PATH", "") if env is not None else None
    if tool == "ffprobe" and not configured:
        ffmpeg = _configured_tool_path("ffmpeg", settings)
        if ffmpeg:
            executable = _resolve_candidate(ffmpeg, path=path)
            if executable:
                sibling = Path(executable).with_name("ffprobe" + Path(executable).suffix)
                if resolved := _resolve_candidate(str(sibling), path=path):
                    return resolved
    if configured:
        if resolved := _resolve_candidate(configured, path=path):
            return resolved
        # Configured path did not resolve; fall back to PATH before failing.
        if resolved := _resolve_candidate(tool, path=path):
            return resolved
        raise FileNotFoundError(f"{tool} executable not found ({configured})")
    if resolved := _resolve_candidate(tool, path=path):
        return resolved
    raise FileNotFoundError(f"{tool} executable not found (PATH)")


def media_tool_command(tool: str, *, env: dict[str, str] | None = None) -> str:
    """Resolve ``ffmpeg`` / ``ffprobe`` for direct subprocess calls.

    Honors ``FFMPEG_PATH`` / ``FFPROBE_PATH`` (including sibling ``ffprobe``) and
    PATH lookup; if neither a configured override nor a PATH binary exists, returns
    ``tool`` so ``subprocess.run`` still raises ``FileNotFoundError`` at exec time
    without breaking unit tests that monkeypatch ``subprocess.run``.
    """
    try:
        return resolve_media_tool(tool, env=env)
    except FileNotFoundError:
        settings = os.environ if env is None else env
        if _configured_tool_path(tool, settings):
            raise
        return tool


def escape_ffmpeg_filter_path(path: str | Path) -> str:
    """Escape a filesystem path for FFmpeg filter options (subtitles, drawtext).

    Returns a Level-1 single-quoted token with Level-2 option metacharacters
    escaped so Windows drive colons (``C:/...``), backslashes, spaces, Unicode
    / CJK characters, brackets, commas, semicolons, equals signs, and single
    quotes survive both FFmpeg's filtergraph parser and option parser.
    """
    normalized = str(path).replace("\\", "/")
    escaped = (
        normalized.replace(":", "\\:")
        .replace("=", "\\=")
        .replace("'", "'\\\\\\''")
    )
    return f"'{escaped}'"


__all__ = [
    "escape_ffmpeg_filter_path",
    "media_tool_command",
    "resolve_media_tool",
]
