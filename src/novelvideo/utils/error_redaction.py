"""Helpers for showing errors and writing logs without leaking secrets."""

from __future__ import annotations

import os
import re
from contextlib import suppress
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode

_SENSITIVE_QUERY_KEYS = frozenset(
    {
        "token",
        "access_token",
        "refresh_token",
        "id_token",
        "auth",
        "authorization",
        "sig",
        "signature",
        "x-amz-signature",
        "x-amz-credential",
        "x-amz-security-token",
        "x-oss-signature",
        "x-oss-security-token",
        "ossaccesskeyid",
        "awsaccesskeyid",
        "googleaccessid",
        "api_key",
        "apikey",
        "key",
        "secret",
        "password",
        "passwd",
        "credential",
        "session",
        "jwt",
    }
)

_SENSITIVE_QUERY_KEY_RE = re.compile(
    r"(?i)(?:^|[_-])(?:token|auth|authorization|sig|signature|credential|secret|password|passwd|api_?key|access_?key|security_?token|session|jwt)$"
)

_URL_QUERY_PARAM_RE = re.compile(
    r"(?i)([?&](?:x-amz-signature|x-amz-credential|x-amz-security-token|"
    r"x-oss-signature|x-oss-security-token|ossaccesskeyid|awsaccesskeyid|"
    r"googleaccessid|access_token|refresh_token|id_token|token|auth|"
    r"authorization|sig|signature|api_key|apikey|secret|password|passwd|"
    r"credential|session|jwt|key)=)([^&#\s\"'<>]+)"
)

_SECRET_PATTERNS = [
    re.compile(r"(?i)(authorization\s*[:=]\s*bearer\s+)[^\s,;\"']+"),
    re.compile(r"(?i)(\bbearer\s+)[A-Za-z0-9._~+/=-]{6,}"),
    re.compile(r"(?i)(x-api-key\s*[:=]\s*)[^\s,;\"']+"),
    re.compile(r"(?i)(api[_-]?key[\"']?\s*[:=]\s*[\"']?)[^\"'\s,;]+"),
    re.compile(r"(?i)(openfilm_studio_key[\"']?\s*[:=]\s*[\"']?)[^\"'\s,;]+"),
    re.compile(r"(?i)(token[\"']?\s*[:=]\s*[\"']?)[^\"'\s,;&]+"),
    re.compile(r"(?i)(secret[\"']?\s*[:=]\s*[\"']?)[^\"'\s,;&]+"),
    re.compile(r"(?i)(password[\"']?\s*[:=]\s*[\"']?)[^\"'\s,;&]+"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{12,}"),
]


def _is_sensitive_query_key(key: str) -> bool:
    lowered = key.strip().lower()
    return lowered in _SENSITIVE_QUERY_KEYS or bool(_SENSITIVE_QUERY_KEY_RE.search(lowered))


def redact_query_string(query: str) -> str:
    """Redact sensitive parameters from a URL query string while preserving benign ones."""
    raw = str(query or "").lstrip("?").strip()
    if not raw:
        return ""
    pairs = parse_qsl(raw, keep_blank_values=True)
    if not pairs:
        return redact_secrets(raw)
    sanitized = [
        (key, "[redacted]" if _is_sensitive_query_key(key) else value)
        for key, value in pairs
    ]
    return urlencode(sanitized)


def redact_secrets(value: Any) -> str:
    text = str(value)
    text = _URL_QUERY_PARAM_RE.sub(r"\1[redacted]", text)
    for pattern in _SECRET_PATTERNS:
        if pattern.groups:
            text = pattern.sub(r"\1[redacted]", text)
        else:
            text = pattern.sub("[redacted]", text)
    return text


def redact_sensitive_text(value: Any) -> str:
    """Alias for ``redact_secrets`` covering headers, keys, tokens, and signed URLs."""
    return redact_secrets(value)


def safe_exception_message(exc: BaseException) -> str:
    message = redact_secrets(exc)
    return message or exc.__class__.__name__


def rotate_log_file_if_oversized(
    log_path: Path,
    *,
    max_bytes: int = 5 * 1024 * 1024,
    backups: int = 2,
) -> bool:
    """Rotate ``log_path`` before appending when it reaches ``max_bytes``."""
    try:
        if not log_path.exists() or log_path.stat().st_size < max_bytes:
            return False
    except OSError:
        return False
    for index in range(max(1, backups), 0, -1):
        src = log_path if index == 1 else log_path.with_name(f"{log_path.name}.{index - 1}")
        dst = log_path.with_name(f"{log_path.name}.{index}")
        if src.exists():
            with suppress(OSError):
                os.replace(src, dst)
    return True


__all__ = [
    "redact_query_string",
    "redact_secrets",
    "redact_sensitive_text",
    "rotate_log_file_if_oversized",
    "safe_exception_message",
]
