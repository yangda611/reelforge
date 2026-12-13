from __future__ import annotations

import json

import pytest
from starlette.requests import Request

from novelvideo.api.app import (
    MAX_REQUEST_BODY_BYTES,
    MAX_UPLOAD_REQUEST_BODY_BYTES,
    RequestBodyLimitMiddleware,
    _request_body_limit,
)


def _multipart_request(path: str) -> Request:
    return Request(
        {
            "type": "http",
            "method": "POST",
            "scheme": "http",
            "server": ("testserver", 80),
            "client": ("testclient", 50000),
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": b"",
            "headers": [(b"content-type", b"multipart/form-data; boundary=test")],
        }
    )


def test_generic_freezone_upload_uses_upload_body_limit() -> None:
    request = _multipart_request("/api/v1/projects/project-1/freezone/upload")

    assert _request_body_limit(request) == MAX_UPLOAD_REQUEST_BODY_BYTES


def test_reference_file_upload_uses_upload_body_limit() -> None:
    request = _multipart_request(
        "/api/v1/projects/project-1/freezone/reference-file-upload"
    )

    assert _request_body_limit(request) == MAX_UPLOAD_REQUEST_BODY_BYTES


def test_non_project_upload_request_keeps_default_body_limit() -> None:
    request = _multipart_request("/api/v1/accounts/import")

    assert _request_body_limit(request) == MAX_REQUEST_BODY_BYTES


@pytest.mark.parametrize("declared,size,status,observed", [
    (None, 8, 200, None),
    (None, 9, 413, 9),
    (1, 9, 413, 9),
    (9, 1, 413, None),
])
async def test_receive_counts_fragmented_bytes(monkeypatch, declared, size, status, observed):
    import novelvideo.api.app as app_module

    monkeypatch.setattr(app_module, "MAX_REQUEST_BODY_BYTES", 8)
    scope = _multipart_request("/api/v1/accounts/import").scope
    if declared is not None:
        scope["headers"].append((b"content-length", str(declared).encode()))
    chunks = iter([
        {"type": "http.request", "body": b"a" * (size - 1), "more_body": True},
        {"type": "http.request", "body": b"z", "more_body": False},
    ])
    sent = []

    async def receive():
        return next(chunks)

    async def send(message):
        sent.append(message)

    async def downstream(scope, receive, send):
        assert (await Request(scope, receive=receive).body()) == b"a" * (size - 1) + b"z"
        await send({"type": "http.response.start", "status": 200, "headers": []})

    await RequestBodyLimitMiddleware(downstream)(scope, receive, send)
    assert sent[0]["status"] == status
    if status == 413:
        assert json.loads(sent[1]["body"])["detail"] == {
            "code": "upload_too_large", "error": "Upload body exceeds the 8-byte limit",
            "field": "body", "limit_bytes": 8, "observed_bytes": observed,
        }


async def test_disconnected_fragmented_body_closes_spool(monkeypatch):
    import tempfile

    import novelvideo.api.app as app_module

    scope = _multipart_request("/api/v1/projects/id/freezone/reference-file-upload").scope
    spooled = []
    factory = tempfile.SpooledTemporaryFile

    def spool(**kwargs):
        result = factory(**kwargs)
        spooled.append(result)
        return result

    frames = iter([
        {"type": "http.request", "body": b"partial", "more_body": True},
        {"type": "http.disconnect"},
    ])

    async def receive():
        return next(frames)

    async def unreachable(*_args):
        pytest.fail("Connected handler called for a disconnected upload")

    monkeypatch.setattr(app_module.tempfile, "SpooledTemporaryFile", spool)
    await RequestBodyLimitMiddleware(unreachable)(scope, receive, unreachable)
    assert len(spooled) == 1 and spooled[0].closed
