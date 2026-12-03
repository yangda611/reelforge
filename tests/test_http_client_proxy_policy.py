"""Tests for unified outbound HTTP proxy policy and transport error formatting."""

from __future__ import annotations

import asyncio
import ssl
from types import SimpleNamespace

import anyio
import httpcore
import httpx
import pytest


def _isolate_ce_settings(monkeypatch, tmp_path):
    from novelvideo import config, model_gateway_settings

    state_dir = tmp_path / "state"
    monkeypatch.setenv("ST_EDITION", "ce")
    monkeypatch.delenv("ST_CONTROL_PLANE_DSN", raising=False)
    monkeypatch.setattr(config, "STATE_DIR", state_dir)
    monkeypatch.setattr(
        model_gateway_settings,
        "_uses_ce_gateway_settings",
        lambda: True,
    )
    return state_dir


def test_resolve_trust_env_precedence(monkeypatch):
    from novelvideo.shared.http_client import resolve_trust_env

    monkeypatch.delenv("NEWAPI_TRUST_ENV", raising=False)
    monkeypatch.delenv("NEWAPI_TEXT_TRUST_ENV", raising=False)

    assert resolve_trust_env() is True
    assert resolve_trust_env(proxy_mode="direct") is False
    assert resolve_trust_env(proxy_mode="system") is True

    monkeypatch.setenv("NEWAPI_TRUST_ENV", "false")
    assert resolve_trust_env() is False
    assert resolve_trust_env(proxy_mode="system") is True

    monkeypatch.setenv("NEWAPI_TEXT_TRUST_ENV", "true")
    assert resolve_trust_env(env_var="NEWAPI_TEXT_TRUST_ENV") is True
    assert resolve_trust_env(proxy_mode="direct", env_var="NEWAPI_TEXT_TRUST_ENV") is False


def test_channel_proxy_mode_normalization():
    from novelvideo.shared.http_client import (
        channel_proxy_mode,
        normalize_channel_settings_proxy_mode,
    )

    assert normalize_channel_settings_proxy_mode({"proxyMode": "DIRECT"}) == {
        "proxyMode": "direct"
    }
    assert normalize_channel_settings_proxy_mode({"proxy_mode": "system"}) == {
        "proxyMode": "system"
    }
    assert normalize_channel_settings_proxy_mode({"proxyMode": "inherit", "x": 1}) == {
        "x": 1
    }
    assert channel_proxy_mode({"settings": {"proxyMode": "direct"}}) == "direct"
    assert channel_proxy_mode({"settings": {}}) == "inherit"


def test_format_transport_error_unwraps_empty_connect_error_chain(monkeypatch):
    from novelvideo.shared import http_client

    monkeypatch.setattr(http_client, "has_active_proxy", lambda _url="": True)

    ssl_err = ssl.SSLEOFError(
        8,
        "[SSL: UNEXPECTED_EOF_WHILE_READING] EOF occurred in violation of protocol (_ssl.c:1011)",
    )
    eof = anyio.EndOfStream()
    eof.__cause__ = ssl_err
    core_err = httpcore.ConnectError(eof)
    core_err.__cause__ = eof
    outer = httpx.ConnectError("")
    outer.__cause__ = core_err

    formatted = http_client.format_transport_error(
        outer,
        url="https://api.lingjingai.fun/v1/images/generations",
        trust_env=True,
    )
    assert formatted.startswith("ConnectError:")
    assert "EndOfStream" in formatted
    assert "SSLEOFError" in formatted
    assert "UNEXPECTED_EOF_WHILE_READING" in formatted
    assert "via_proxy=system" in formatted

    direct_formatted = http_client.format_transport_error(
        outer,
        url="https://api.lingjingai.fun/v1/images/generations",
        trust_env=False,
    )
    assert "via_proxy=direct" in direct_formatted


def test_format_transport_error_redacts_secrets():
    from novelvideo.shared.http_client import format_transport_error

    err = httpx.ConnectError("Authorization: Bearer sk-secret-value-12345")
    formatted = format_transport_error(err, trust_env=False)
    assert "sk-secret-value-12345" not in formatted
    assert "[redacted]" in formatted


def test_channel_direct_proxy_mode_wires_text_image_video_audio_and_probe(
    monkeypatch, tmp_path
):
    from novelvideo import config, model_gateway_settings
    from novelvideo.generators import indextts2_fal, nanobanana_grid, video_generator

    _isolate_ce_settings(monkeypatch, tmp_path)
    monkeypatch.delenv("NEWAPI_TRUST_ENV", raising=False)
    monkeypatch.delenv("NEWAPI_TEXT_TRUST_ENV", raising=False)

    saved = model_gateway_settings.save_newapi_provider_channels(
        [
            {
                "id": "lingjing",
                "provider": "openai",
                "name": "LingJing",
                "upstreamKey": "sk-lingjing-secret",
                "baseUrl": "https://api.lingjingai.fun",
                "settings": {"proxyMode": "direct"},
            }
        ]
    )
    assert saved[0]["settings"] == {"proxyMode": "direct"}
    model_gateway_settings.set_direct_multi_channel_mode(True)
    model_gateway_settings.save_feature_model_mappings(
        {
            "S9_STORYBOARD": {
                "provider": "openai",
                "channelId": "lingjing",
                "upstreamModel": "gpt-test",
            }
        }
    )
    model_gateway_settings.save_newapi_media_model_mappings(
        {
            "doubao-seedream-5-5": {
                "provider": "openai",
                "channelId": "lingjing",
                "upstreamModel": "doubao-seedream-5-5",
                "mediaType": "image",
            },
            "seedance-test": {
                "provider": "openai",
                "channelId": "lingjing",
                "upstreamModel": "seedance-test",
                "mediaType": "video",
            },
            "index-tts-2": {
                "provider": "openai",
                "channelId": "lingjing",
                "upstreamModel": "index-tts-2",
                "mediaType": "audio",
            },
        }
    )

    # 1. Text client respects channel proxyMode=direct even when env is unset
    llm_cfg = model_gateway_settings.get_effective_llm_config("S9_STORYBOARD")
    assert llm_cfg.proxy_mode == "direct"
    text_model = config.get_newapi_text_pydantic_model("S9_STORYBOARD")
    try:
        assert text_model.provider._own_http_client.trust_env is False
    finally:
        asyncio.run(text_model.provider._own_http_client.aclose())

    # 2. Channel model discovery & probe respect proxyMode=direct and format ConnectError
    seen_sync_clients: list[dict] = []

    class FakeSyncClient:
        def __init__(self, **kwargs):
            seen_sync_clients.append(kwargs)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def get(self, url, **_kwargs):
            ssl_err = ssl.SSLEOFError(8, "EOF occurred in violation of protocol")
            err = httpx.ConnectError("")
            err.__cause__ = ssl_err
            raise err

    monkeypatch.setattr(httpx, "Client", FakeSyncClient)
    probe = model_gateway_settings.probe_model_gateway(
        llm_cfg.base_url,
        llm_cfg.api_key,
        model=llm_cfg.model,
        proxy_mode=llm_cfg.proxy_mode,
    )
    assert probe["status"] == "unreachable"
    assert "SSLEOFError" in probe["message"]
    assert "via_proxy=direct" in probe["message"]
    assert seen_sync_clients[-1]["trust_env"] is False

    # 3. Image call respects proxyMode=direct, sets bounded connect timeout, and unwraps ConnectError
    seen_async_clients: list[dict] = []

    class FakeAsyncClient:
        def __init__(self, **kwargs):
            seen_async_clients.append(kwargs)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, url, **_kwargs):
            ssl_err = ssl.SSLEOFError(8, "[SSL: UNEXPECTED_EOF_WHILE_READING]")
            err = httpx.ConnectError("")
            err.__cause__ = ssl_err
            raise err

    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)
    monkeypatch.setattr(
        nanobanana_grid,
        "get_usage_meter",
        lambda: SimpleNamespace(
            reserve_current_model_call_credit=lambda **_k: asyncio.sleep(0, result="res-1"),
            refund_model_call_credit_reservation=lambda *_a, **_k: asyncio.sleep(0),
        ),
    )

    img, _text, img_err = asyncio.run(
        nanobanana_grid._call_newapi_image_api(
            api_key="ignored",
            model="doubao-seedream-5-5",
            prompt="portrait",
            image_config={"aspect_ratio": "3:4", "image_size": "2K"},
        )
    )
    assert img is None
    assert seen_async_clients[-1]["trust_env"] is False
    assert seen_async_clients[-1]["timeout"].connect == 30.0
    assert "请求异常: ConnectError:" in img_err
    assert "SSLEOFError" in img_err
    assert "via_proxy=direct" in img_err

    # 4. Audio (IndexTTS2) respects proxyMode=direct
    tts = indextts2_fal.IndexTTS2FalClient(provider="newapi", model="index-tts-2")
    assert tts.proxy_mode == "direct"
    tts_res = asyncio.run(
        tts.generate(
            prompt="hello",
            audio_url="https://example.test/ref.wav",
            output_path=tmp_path / "out.wav",
        )
    )
    assert tts_res.success is False
    assert seen_async_clients[-1]["trust_env"] is False
    assert "SSLEOFError" in tts_res.error

    # 5. Video (NewApiVideoGenerator) respects proxyMode=direct (and system when set)
    seen_aiohttp: list[dict] = []

    class FakeAiohttpSession:
        def __init__(self, **kwargs):
            seen_aiohttp.append(kwargs)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        def post(self, *args, **kwargs):
            raise RuntimeError("stop-after-session-init")

    monkeypatch.setattr(video_generator.aiohttp, "ClientSession", FakeAiohttpSession)
    vgen = video_generator.NewApiVideoGenerator(model="seedance-test")
    assert vgen.proxy_mode == "direct"
    with pytest.raises(RuntimeError, match="stop-after-session-init"):
        asyncio.run(vgen._post_json("https://api.lingjingai.fun/v1/videos", {}))
    assert seen_aiohttp[-1]["trust_env"] is False
