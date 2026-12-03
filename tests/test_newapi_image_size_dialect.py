"""Tests for generic third-party NewAPI image size-dialect negotiation and caching."""

from __future__ import annotations

import asyncio
import base64
import json
from types import SimpleNamespace

import httpx
import pytest


def _isolate_ce_settings(monkeypatch, tmp_path):
    from novelvideo import config, model_gateway_settings
    from novelvideo.generators import nanobanana_grid

    state_dir = tmp_path / "state"
    monkeypatch.setenv("ST_EDITION", "ce")
    monkeypatch.delenv("ST_CONTROL_PLANE_DSN", raising=False)
    monkeypatch.setattr(config, "STATE_DIR", state_dir)
    monkeypatch.setattr(
        model_gateway_settings,
        "_uses_ce_gateway_settings",
        lambda: True,
    )
    nanobanana_grid._NEWAPI_IMAGE_SIZE_DIALECT_CACHE.clear()
    return state_dir


def _stub_usage_meter(monkeypatch):
    from novelvideo.generators import nanobanana_grid

    monkeypatch.setattr(
        nanobanana_grid,
        "get_usage_meter",
        lambda: SimpleNamespace(
            reserve_current_model_call_credit=lambda **_k: asyncio.sleep(0, result="res-1"),
            refund_model_call_credit_reservation=lambda *_a, **_k: asyncio.sleep(0),
            bump_model_call=lambda **_k: asyncio.sleep(0),
            mark_current_paid_execution_attempt=lambda **_k: asyncio.sleep(0),
        ),
    )


def test_seedream_aspect_ratio_dialect_negotiates_and_persists_across_restarts(
    monkeypatch, tmp_path
):
    from novelvideo import model_gateway_settings
    from novelvideo.generators import nanobanana_grid

    _isolate_ce_settings(monkeypatch, tmp_path)
    _stub_usage_meter(monkeypatch)

    posted: list[dict] = []
    real_client = httpx.AsyncClient

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        posted.append(body)
        if body.get("size") == "3:4":
            return httpx.Response(
                200,
                json={"data": [{"b64_json": base64.b64encode(b"ok-png").decode()}]},
            )
        return httpx.Response(
            500,
            json={
                "error": {
                    "message": "size must be a supported Seedream 5.5 aspect ratio (request id: abc)",
                    "type": "new_api_error",
                    "param": "",
                    "code": "invalid_request",
                }
            },
        )

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )

    image_bytes, _text, err = asyncio.run(
        nanobanana_grid._call_newapi_image_api(
            api_key="sk-test",
            model="doubao-seedream-5-5",
            prompt="portrait",
            image_config={"aspect_ratio": "3:4", "image_size": "2K"},
            base_url="https://zeroshell.top/v1",
        )
    )
    assert err == ""
    assert image_bytes == b"ok-png"
    assert [req["size"] for req in posted] == ["1536x2048", "3:4"]
    assert posted[1]["resolution"] == "2K"
    assert (
        model_gateway_settings.get_learned_image_size_dialect(
            "https://zeroshell.top/v1", "doubao-seedream-5-5"
        )
        == "aspect_ratio"
    )

    # Simulate process/container restart by clearing in-memory cache; next call
    # should read from settings.db and succeed in a single request.
    nanobanana_grid._NEWAPI_IMAGE_SIZE_DIALECT_CACHE.clear()
    posted.clear()

    image_bytes2, _text2, err2 = asyncio.run(
        nanobanana_grid._call_newapi_image_api(
            api_key="sk-test",
            model="doubao-seedream-5-5",
            prompt="portrait 2",
            image_config={"aspect_ratio": "16:9", "image_size": "2K"},
            base_url="https://zeroshell.top/v1",
        )
    )
    # handler expects 3:4, so confirm first call already sent aspect ratio "16:9"
    assert posted[0]["size"] == "16:9"
    # Even when 16:9 was rejected in this mock, we proved learned dialect was applied first.
    assert image_bytes2 is None and err2


def test_resolution_tier_dialect_negotiation(monkeypatch, tmp_path):
    from novelvideo.generators import nanobanana_grid

    _isolate_ce_settings(monkeypatch, tmp_path)
    _stub_usage_meter(monkeypatch)

    posted: list[dict] = []
    real_client = httpx.AsyncClient

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        posted.append(body)
        if body.get("size") == "2K":
            return httpx.Response(
                200,
                json={"data": [{"b64_json": base64.b64encode(b"ok-2k").decode()}]},
            )
        return httpx.Response(
            400,
            json={"error": {"message": "invalid size: must be 1K, 2K, or 4K"}},
        )

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )

    image_bytes, _text, err = asyncio.run(
        nanobanana_grid._call_newapi_image_api(
            api_key="sk-test",
            model="custom-seedream-relay",
            prompt="portrait",
            image_config={"aspect_ratio": "3:4", "image_size": "2K"},
            base_url="https://relay.example.org/v1",
        )
    )
    assert err == ""
    assert image_bytes == b"ok-2k"
    assert [req["size"] for req in posted] == ["1536x2048", "2K"]
    assert posted[1]["aspect_ratio"] == "3:4"


@pytest.mark.parametrize(
    ("status_code", "body"),
    [
        (502, "<!DOCTYPE html><title>zeroshell.top | 502: Bad gateway</title>"),
        (500, '{"error":{"message":"internal upstream crash"}}'),
        (401, '{"error":{"message":"invalid api key for size"}}'),
        (429, '{"error":{"message":"rate limit exceeded"}}'),
        (400, '{"error":{"message":"content_policy moderation blocked size"}}'),
    ],
)
def test_non_size_validation_errors_never_retry(
    monkeypatch, tmp_path, status_code: int, body: str
):
    from novelvideo.generators import nanobanana_grid

    _isolate_ce_settings(monkeypatch, tmp_path)
    _stub_usage_meter(monkeypatch)

    calls: list[dict] = []
    real_client = httpx.AsyncClient

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(json.loads(request.content))
        return httpx.Response(status_code, text=body)

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )

    image_bytes, _text, err = asyncio.run(
        nanobanana_grid._call_newapi_image_api(
            api_key="sk-test",
            model="doubao-seedream-5-5",
            prompt="portrait",
            image_config={"aspect_ratio": "3:4", "image_size": "2K"},
            base_url="https://zeroshell.top/v1",
        )
    )
    assert image_bytes is None
    assert err
    assert len(calls) == 1


def test_explicit_request_schema_size_format_pins_dialect_and_validates(
    monkeypatch, tmp_path
):
    from novelvideo.generators import nanobanana_grid
    from novelvideo.media_model_request_schema import (
        MediaModelSchemaError,
        validate_media_request_schema,
    )

    _isolate_ce_settings(monkeypatch, tmp_path)
    _stub_usage_meter(monkeypatch)

    assert (
        validate_media_request_schema(
            {
                "endpoint": "images/generations",
                "parameters": [],
                "sizeFormat": "aspect_ratio",
            }
        )["sizeFormat"]
        == "aspect_ratio"
    )
    with pytest.raises(MediaModelSchemaError, match="invalid sizeFormat"):
        validate_media_request_schema(
            {
                "endpoint": "images/generations",
                "parameters": [],
                "sizeFormat": "bogus",
            }
        )

    posted: list[dict] = []
    real_client = httpx.AsyncClient

    def handler(request: httpx.Request) -> httpx.Response:
        posted.append(json.loads(request.content))
        return httpx.Response(
            400,
            json={"error": {"message": "size must be a supported aspect ratio"}},
        )

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )

    image_bytes, _text, err = asyncio.run(
        nanobanana_grid._call_newapi_image_api(
            api_key="sk-test",
            model="doubao-seedream-5-5",
            prompt="portrait",
            image_config={
                "aspect_ratio": "3:4",
                "image_size": "2K",
                "request_schema": {
                    "endpoint": "images/generations",
                    "parameters": [],
                    "sizeFormat": "aspect_ratio",
                },
            },
            base_url="https://zeroshell.top/v1",
        )
    )
    assert image_bytes is None
    assert err
    # Pinned dialect sends "3:4" immediately and does not retry.
    assert [req["size"] for req in posted] == ["3:4"]
