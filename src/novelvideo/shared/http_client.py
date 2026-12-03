"""Unified outbound HTTP client factory, proxy policy, and transport diagnostics."""

from __future__ import annotations

import os
import urllib.request
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlparse

from novelvideo.utils.error_redaction import redact_secrets

PROXY_MODE_INHERIT = "inherit"
PROXY_MODE_SYSTEM = "system"
PROXY_MODE_DIRECT = "direct"
VALID_PROXY_MODES = frozenset({PROXY_MODE_INHERIT, PROXY_MODE_SYSTEM, PROXY_MODE_DIRECT})

_TRUTHY_ENV_VALUES = frozenset({"1", "true", "yes", "on"})
_PROXY_ENV_KEYS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
)
_DEFAULT_CONNECT_TIMEOUT_CAP_SECONDS = 30.0


def normalize_proxy_mode(value: object) -> str:
    """Normalize a channel proxy mode into ``inherit``, ``system``, or ``direct``."""
    clean = str(value or "").strip().lower()
    if clean in VALID_PROXY_MODES:
        return clean
    if clean in {"default", "auto"}:
        return PROXY_MODE_INHERIT
    return PROXY_MODE_INHERIT


def normalize_channel_settings_proxy_mode(
    settings: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Return a copy of channel settings with normalized ``proxyMode``."""
    if not isinstance(settings, Mapping):
        return {}
    cleaned = dict(settings)
    if "proxyMode" in cleaned or "proxy_mode" in cleaned:
        raw_mode = cleaned.get("proxyMode")
        if raw_mode is None:
            raw_mode = cleaned.get("proxy_mode")
        cleaned.pop("proxy_mode", None)
        mode = normalize_proxy_mode(raw_mode)
        if mode == PROXY_MODE_INHERIT:
            cleaned.pop("proxyMode", None)
        else:
            cleaned["proxyMode"] = mode
    return cleaned


def channel_proxy_mode(channel_or_settings: Mapping[str, Any] | None) -> str:
    """Extract normalized ``proxyMode`` from a channel dict or its ``settings`` map."""
    if not isinstance(channel_or_settings, Mapping):
        return PROXY_MODE_INHERIT
    raw = channel_or_settings.get("proxyMode")
    if raw is None:
        raw = channel_or_settings.get("proxy_mode")
    if raw is None:
        nested = channel_or_settings.get("settings")
        if isinstance(nested, Mapping):
            raw = nested.get("proxyMode")
            if raw is None:
                raw = nested.get("proxy_mode")
    return normalize_proxy_mode(raw)


def _parse_env_bool(name: str) -> bool | None:
    raw = os.environ.get(name)
    if raw is None:
        return None
    clean = raw.strip().lower()
    if not clean:
        return None
    return clean in _TRUTHY_ENV_VALUES


def resolve_trust_env(
    *,
    proxy_mode: str | None = None,
    env_var: str | None = None,
    default: bool = True,
) -> bool:
    """Resolve ``trust_env`` consistently across httpx and aiohttp clients.

    Precedence:
    1. Explicit channel/caller ``proxy_mode`` (``direct`` -> False, ``system`` -> True)
    2. Caller-specific env var (e.g. ``NEWAPI_TEXT_TRUST_ENV``) when set
    3. Global ``NEWAPI_TRUST_ENV`` env var when set
    4. ``default`` (True)
    """
    mode = normalize_proxy_mode(proxy_mode)
    if mode == PROXY_MODE_DIRECT:
        return False
    if mode == PROXY_MODE_SYSTEM:
        return True
    if env_var:
        scoped = _parse_env_bool(env_var)
        if scoped is not None:
            return scoped
    global_flag = _parse_env_bool("NEWAPI_TRUST_ENV")
    if global_flag is not None:
        return global_flag
    return default


def has_active_proxy(url: str = "") -> bool:
    """Return True if process/OS proxy settings apply to ``url`` (without secrets)."""
    parsed = urlparse(str(url or "").strip())
    host = (parsed.hostname or "").strip()
    if host and urllib.request.proxy_bypass(host):
        return False
    proxies = urllib.request.getproxies()
    scheme = (parsed.scheme or "").strip().lower()
    if scheme and proxies.get(scheme):
        return True
    if any(proxies.get(key) for key in ("https", "http", "all")):
        return True
    return any(bool(os.environ.get(key, "").strip()) for key in _PROXY_ENV_KEYS)


def build_httpx_timeout(
    timeout: Any,
    *,
    connect_cap: float = _DEFAULT_CONNECT_TIMEOUT_CAP_SECONDS,
) -> Any:
    """Convert scalar timeouts into ``httpx.Timeout`` with a bounded connect timeout."""
    import httpx

    if timeout is None or isinstance(timeout, httpx.Timeout):
        return timeout
    if isinstance(timeout, (int, float)):
        total = float(timeout)
        return httpx.Timeout(total, connect=min(float(connect_cap), total))
    return timeout


def build_httpx_async_client(
    *,
    timeout: Any = 30.0,
    proxy_mode: str | None = None,
    trust_env: bool | None = None,
    env_var: str | None = None,
    connect_cap: float = _DEFAULT_CONNECT_TIMEOUT_CAP_SECONDS,
    **kwargs: Any,
):
    """Build an ``httpx.AsyncClient`` with unified timeout and proxy resolution."""
    import httpx

    resolved_trust_env = (
        bool(trust_env)
        if trust_env is not None
        else resolve_trust_env(proxy_mode=proxy_mode, env_var=env_var)
    )
    resolved_timeout = build_httpx_timeout(timeout, connect_cap=connect_cap)
    return httpx.AsyncClient(
        timeout=resolved_timeout,
        trust_env=resolved_trust_env,
        **kwargs,
    )


def build_httpx_client(
    *,
    timeout: Any = 15.0,
    proxy_mode: str | None = None,
    trust_env: bool | None = None,
    env_var: str | None = None,
    connect_cap: float = _DEFAULT_CONNECT_TIMEOUT_CAP_SECONDS,
    **kwargs: Any,
):
    """Build a synchronous ``httpx.Client`` with unified timeout and proxy resolution."""
    import httpx

    resolved_trust_env = (
        bool(trust_env)
        if trust_env is not None
        else resolve_trust_env(proxy_mode=proxy_mode, env_var=env_var)
    )
    resolved_timeout = build_httpx_timeout(timeout, connect_cap=connect_cap)
    return httpx.Client(
        timeout=resolved_timeout,
        trust_env=resolved_trust_env,
        **kwargs,
    )


def aiohttp_session_kwargs(
    *,
    proxy_mode: str | None = None,
    trust_env: bool | None = None,
    env_var: str | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Build ``aiohttp.ClientSession`` kwargs sharing the unified proxy resolution."""
    resolved_trust_env = (
        bool(trust_env)
        if trust_env is not None
        else resolve_trust_env(proxy_mode=proxy_mode, env_var=env_var)
    )
    return {
        **kwargs,
        "trust_env": resolved_trust_env,
    }


def _clean_exception_message(exc: BaseException) -> str:
    text = redact_secrets(str(exc)).strip()
    if text in {"", "''", '""'}:
        return ""
    return text


def format_transport_error(
    exc: BaseException,
    *,
    url: str = "",
    trust_env: bool | None = None,
    proxy_mode: str | None = None,
    env_var: str | None = None,
) -> str:
    """Format a transport/connection exception including its root-cause chain and proxy hint."""
    root_name = type(exc).__name__
    chain_parts: list[str] = []
    seen_ids: set[int] = set()
    seen_parts: set[str] = set()
    current: BaseException | None = exc
    depth = 0
    while current is not None and depth < 12:
        if id(current) in seen_ids:
            break
        seen_ids.add(id(current))
        name = type(current).__name__
        msg = _clean_exception_message(current)
        if depth == 0:
            if msg:
                part = f"{name}: {msg}"
                chain_parts.append(part)
                seen_parts.add(part)
        else:
            if msg:
                part = f"{name}: {msg}"
                if part not in seen_parts:
                    chain_parts.append(part)
                    seen_parts.add(part)
            elif name != root_name and name not in seen_parts:
                chain_parts.append(name)
                seen_parts.add(name)
        current = current.__cause__ or current.__context__
        depth += 1

    if not chain_parts:
        summary = root_name
    elif chain_parts[0].startswith(f"{root_name}:"):
        summary = " -> ".join(chain_parts)
    else:
        summary = f"{root_name}: " + " -> ".join(chain_parts)

    resolved_trust_env = (
        bool(trust_env)
        if trust_env is not None
        else resolve_trust_env(proxy_mode=proxy_mode, env_var=env_var)
    )
    if resolved_trust_env and has_active_proxy(url):
        return f"{summary} (via_proxy=system)"
    if not resolved_trust_env:
        return f"{summary} (via_proxy=direct)"
    return summary


__all__ = [
    "PROXY_MODE_DIRECT",
    "PROXY_MODE_INHERIT",
    "PROXY_MODE_SYSTEM",
    "VALID_PROXY_MODES",
    "aiohttp_session_kwargs",
    "build_httpx_async_client",
    "build_httpx_client",
    "build_httpx_timeout",
    "channel_proxy_mode",
    "format_transport_error",
    "has_active_proxy",
    "normalize_channel_settings_proxy_mode",
    "normalize_proxy_mode",
    "resolve_trust_env",
]
