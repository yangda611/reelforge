"""Model gateway configuration endpoints for CE."""

from __future__ import annotations

import asyncio
from typing import Any
from urllib.parse import urlparse

import httpx
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from novelvideo import config as app_config
from novelvideo.api.auth import get_api_user
from novelvideo.chat.codex_app_server import restart_shared_codex_runtime_when_idle
from novelvideo.i18n_message import lmsg, message_text
from novelvideo.model_gateway_settings import (
    AGENT_LLM_MODE_INHERIT,
    AGENT_LLM_MODE_THIRD_PARTY,
    MODE_CUSTOM,
    CUSTOM_LLM_MODE_ADVANCED,
    CUSTOM_LLM_MODE_RELAYCLAW_BRAINCLAW,
    MODE_OFFICIAL,
    MODE_HYBRID,
    build_gateway_media_catalog,
    build_media_relay_status,
    build_model_gateway_status,
    build_newapi_provider_channels_status,
    fetch_direct_channel_models,
    get_bundled_media_catalog_entries,
    get_effective_llm_config,
    get_feature_model_mappings,
    get_model_gateway_settings,
    get_effective_media_relay_config,
    get_official_media_catalog_update_status,
    is_direct_multi_channel_mode,
    normalize_relay_base_url,
    normalize_api_key,
    parse_comfyui_channel_workflows,
    probe_model_gateway,
    save_feature_model_mappings,
    save_media_relay_config,
    save_agent_llm_config,
    save_llm_reasoning_settings,
    save_official_media_catalog_auto_update,
    save_official_newapi_key,
    save_official_text_model,
    save_relayclaw_brainclaw_key,
    save_custom_newapi_gateway,
    save_newapi_database_config,
    save_newapi_embedding_model_config,
    save_newapi_media_model_mappings,
    get_newapi_media_model_mappings,
    get_newapi_embedding_model_config,
    save_newapi_provider_channels,
    get_newapi_provider_channel,
    get_newapi_provider_channels,
    set_direct_multi_channel_mode,
    set_model_gateway_mode,
    set_custom_llm_mode,
    test_official_gateway,
)
from novelvideo.official_media_catalog_remote import (
    check_official_media_catalog_update,
)
from novelvideo.model_gateway_runtime import refresh_model_gateway_runtime
from novelvideo.service_operation_gate import (
    ServiceOperationExcluded,
    require_legacy_local_service_operation,
)
from novelvideo.shared.runtime_env import is_ce_effective
from novelvideo.media_model_request_schema import (
    MEDIA_MODEL_CATALOG_TYPES,
    default_media_model_request,
    validate_media_model_catalog_config,
)
from novelvideo.newapi_provisioner import (
    build_channel_payload,
    build_provisioner_status,
    create_or_reuse_relay_token,
    curate_channel_types,
    ensure_newapi_setup,
    ensure_admin_access_token,
    fetch_provider_channel_models,
    get_provisioner_config,
    list_builtin_channel_types,
    list_channel_types,
    mask_token,
    NewApiSetupCredentials,
    AsyncNewApiChannels,
    provisioner_enabled,
    ServiceControlEgressDenied,
    require_provisioner_enabled,
    upsert_channel,
    update_provider_channel_credentials,
)

router = APIRouter(prefix="/model-gateway")
_COMFYUI_SYNC_SECONDS = 25


async def _require_comfyui_management(request: Request) -> None:
    user = await get_api_user(request)
    if user.get("role") not in {"owner", "admin"} or user.get("credential_kind") in {
        "agent_session", "local_trusted_agent",
    }:
        raise HTTPException(403, detail="ComfyUI management requires a local administrator")


async def _sync_comfyui_channels(payloads: list[dict]) -> None:
    async with asyncio.timeout(_COMFYUI_SYNC_SECONDS), httpx.AsyncClient(timeout=10.0) as client:
        channels = AsyncNewApiChannels(get_provisioner_config(), client)
        await channels.connect()
        for payload in payloads:
            await channels.upsert(payload)


async def _delete_comfyui_channel() -> bool:
    async with asyncio.timeout(_COMFYUI_SYNC_SECONDS), httpx.AsyncClient(timeout=10.0) as client:
        channels = AsyncNewApiChannels(get_provisioner_config(), client)
        await channels.connect()
        return await channels.delete(name="DC-comfyui", channel_type=63)


def _refresh_runtime_after_gateway_write() -> dict[str, Any]:
    """Refresh caches and invalidate the effective Agent route on every worker."""

    runtime = refresh_model_gateway_runtime()
    runtime["codexAppServer"] = restart_shared_codex_runtime_when_idle()
    return runtime


OFFICIAL_ONLY_MEDIA_MODEL_NAMES = {
    "seedance-2.0-value",
    "seedance-2.0-fast-value",
}
COMFY_WORKFLOW_MANAGED_CONFIG_KEY = "_dcManagedByWorkflow"


def _default_comfyui_media_model_config(
    model: str, *, workflow_ids: list[str] | None = None
) -> dict[str, Any]:
    route_tokens = {
        token
        for value in (workflow_ids or [model])
        for token in str(value or "").strip().lower().replace("-", "_").split("_")
    }
    supported_modes: list[str] = []
    reference_limits: dict[str, int | bool] = {}
    is_minimax_h3_local = model.strip().lower() == "minimax-h3-local"
    resolution_options = (
        ["480p", "768p", "1080p"]
        if is_minimax_h3_local
        else ["480p", "640p"]
    )
    ratio_options = (
        ["21:9", "16:9", "4:3", "1:1", "3:4", "9:16"]
        if is_minimax_h3_local
        else ["16:9", "1:1"]
        if "i2v" in route_tokens
        else ["1:1", "16:9"]
    )
    if "t2v" in route_tokens or not route_tokens.intersection({"i2v", "r2v"}):
        supported_modes.append("text_to_video")
    if "i2v" in route_tokens:
        supported_modes.extend(
            ["first_frame"]
            if is_minimax_h3_local
            else ["image_to_video", "image_reference"]
        )
        reference_limits["referenceImageMax"] = 1
    if "r2v" in route_tokens:
        supported_modes.append("all_reference")
        reference_limits = {
            "referenceImageMax": 9,
            "referenceVideoMax": 3,
            "referenceAudioMax": 3,
        }
    return {
        "request": {"endpoint": "video/generations", "parameters": []},
        "resolutionOptions": resolution_options,
        "ratioOptions": ratio_options,
        "minDuration": 4,
        "maxDuration": 15,
        "supportedModes": supported_modes,
        **reference_limits,
        COMFY_WORKFLOW_MANAGED_CONFIG_KEY: True,
    }


def _comfyui_media_model_config(
    model: str,
    previous: dict[str, Any] | None,
    *,
    workflow_ids: list[str] | None = None,
) -> dict[str, Any]:
    current = previous if isinstance(previous, dict) else {}
    # Older channel saves created workflow models with only a request block.
    # Backfill those records, while leaving any user-authored capabilities intact.
    if set(current).issubset({"request", COMFY_WORKFLOW_MANAGED_CONFIG_KEY}):
        return {
            **_default_comfyui_media_model_config(
                model,
                workflow_ids=workflow_ids,
            ),
            **current,
        }
    return current


def require_ce_edition_management() -> None:
    """Reject CE-local gateway mutations from an EE-composed process."""
    try:
        require_legacy_local_service_operation()
    except ServiceOperationExcluded as exc:
        raise PermissionError(exc.code) from None
    if not is_ce_effective():
        raise ServiceControlEgressDenied()


def require_ce_gateway_management() -> None:
    """Reject CE-local NewAPI provisioner mutations from EE or disabled processes."""
    require_ce_edition_management()
    require_provisioner_enabled()


class OfficialGatewayBody(BaseModel):
    new_api_base_url: str | None = Field(default=None, alias="newApiBaseUrl")
    new_api_api_key: str = Field(alias="newApiApiKey")
    # Text model to use when the Official channel points at a third-party
    # gateway. When omitted the save probes the gateway's /v1/models list
    # and picks one; when the base URL is the official RelayClaw relay the
    # model is always "brainclaw" and this field is ignored.
    text_model: str | None = Field(default=None, alias="textModel")


class OfficialMediaCatalogPreferencesBody(BaseModel):
    auto_update: bool = Field(alias="autoUpdate")


class BrainClawGatewayBody(BaseModel):
    new_api_base_url: str | None = Field(default=None, alias="newApiBaseUrl")
    new_api_api_key: str | None = Field(default=None, alias="newApiApiKey")


class CustomLlmModeBody(BaseModel):
    mode: str


class AgentLlmConfigBody(BaseModel):
    mode: str
    base_url: str | None = Field(default=None, alias="baseUrl")
    api_key: str | None = Field(default=None, alias="apiKey")
    model: str | None = None


class LlmReasoningConfigBody(BaseModel):
    default_effort: str | None = Field(default=None, alias="defaultEffort")
    feature_efforts: dict[str, str | None] | None = Field(
        default=None, alias="featureEfforts"
    )
    replace_features: bool = Field(default=False, alias="replaceFeatures")


class MediaRelayConfigBody(BaseModel):
    provider: str = "aliyun_oss"
    ttl_seconds: int = Field(default=1800, alias="ttlSeconds")
    endpoint: str | None = None
    bucket: str | None = None
    access_key_id: str | None = Field(default=None, alias="accessKeyId")
    access_key_secret: str | None = Field(default=None, alias="accessKeySecret")
    cloud_name: str | None = Field(default=None, alias="cloudName")
    cloudinary_api_key: str | None = Field(default=None, alias="apiKey")
    cloudinary_api_secret: str | None = Field(default=None, alias="apiSecret")
    cloudinary_folder: str | None = Field(default=None, alias="apiFolder")
    s3_endpoint: str | None = Field(default=None, alias="s3Endpoint")
    s3_bucket: str | None = Field(default=None, alias="s3Bucket")
    s3_access_key_id: str | None = Field(default=None, alias="s3AccessKeyId")
    s3_access_key_secret: str | None = Field(default=None, alias="s3AccessKeySecret")
    s3_region: str | None = Field(default=None, alias="s3Region")
    s3_path_style: bool | None = Field(default=None, alias="s3PathStyle")


class NewApiDatabaseBody(BaseModel):
    sql_dsn: str | None = Field(default=None, alias="sqlDsn")
    sqlite_path: str | None = Field(default=None, alias="sqlitePath")
    admin_username: str | None = Field(default=None, alias="adminUsername")


class NewApiInitBody(BaseModel):
    new_api_base_url: str | None = Field(default=None, alias="newApiBaseUrl")
    database: NewApiDatabaseBody | None = None
    setup_username: str | None = Field(default=None, alias="setupUsername")
    setup_password: str | None = Field(default=None, alias="setupPassword")
    setup_confirm_password: str | None = Field(
        default=None, alias="setupConfirmPassword"
    )
    token_name: str | None = Field(default=None, alias="tokenName")
    group: str = "default"
    unlimited_quota: bool = Field(default=True, alias="unlimitedQuota")
    remain_quota: int = Field(default=0, alias="remainQuota")
    expired_time: int = Field(default=-1, alias="expiredTime")
    reuse_existing: bool = Field(default=True, alias="reuseExisting")


class CreateChannelBody(BaseModel):
    new_api_base_url: str | None = Field(default=None, alias="newApiBaseUrl")
    database: NewApiDatabaseBody | None = None
    provider: str = "ali"
    type: int | None = None
    name: str | None = None
    upstream_key: str | None = Field(default=None, alias="upstreamKey")
    model_mapping: dict[str, str] = Field(alias="modelMapping")
    group: str = "default"
    priority: int | None = None
    weight: int = 0
    base_url: str | None = Field(default=None, alias="baseUrl")
    test_model: str | None = Field(default=None, alias="testModel")
    settings: dict[str, Any] = Field(default_factory=dict)


class ChannelSpec(BaseModel):
    provider: str = "ali"
    type: int | None = None
    name: str | None = None
    upstream_key: str | None = Field(default=None, alias="upstreamKey")
    model_mapping: dict[str, str] = Field(alias="modelMapping")
    group: str = "default"
    priority: int | None = None
    weight: int = 0
    base_url: str | None = Field(default=None, alias="baseUrl")
    test_model: str | None = Field(default=None, alias="testModel")
    settings: dict[str, Any] = Field(default_factory=dict)


class CreateChannelsBatchBody(BaseModel):
    new_api_base_url: str | None = Field(default=None, alias="newApiBaseUrl")
    database: NewApiDatabaseBody | None = None
    channels: list[ChannelSpec] = Field(min_length=1)


class ProviderChannelConfigBody(BaseModel):
    id: str | None = None
    provider: str
    name: str | None = None
    type: int | None = None
    upstream_key: str | None = Field(default=None, alias="upstreamKey")
    clear_key: bool = Field(default=False, alias="clearKey")
    base_url: str | None = Field(default=None, alias="baseUrl")
    priority: int | None = None
    settings: dict[str, Any] = Field(default_factory=dict)


class SaveProviderChannelsBody(BaseModel):
    channels: list[ProviderChannelConfigBody] = Field(default_factory=list)
    preserve_unmentioned: bool = Field(default=False, alias="preserveUnmentioned")


class SyncProviderChannelBody(BaseModel):
    new_api_base_url: str | None = Field(default=None, alias="newApiBaseUrl")
    database: NewApiDatabaseBody | None = None
    provider: str
    upstream_key: str | None = Field(default=None, alias="upstreamKey")
    base_url: str | None = Field(default=None, alias="baseUrl")


class ProviderChannelModelsBody(BaseModel):
    new_api_base_url: str | None = Field(default=None, alias="newApiBaseUrl")
    database: NewApiDatabaseBody | None = None
    provider: str
    type: int | None = None


class DirectChannelModelsBody(BaseModel):
    channel_id: str | None = Field(default=None, alias="channelId")
    provider: str = ""
    base_url: str | None = Field(default=None, alias="baseUrl")
    api_key: str | None = Field(default=None, alias="apiKey")
    proxy_mode: str | None = Field(default=None, alias="proxyMode")


class FeatureModelMappingBody(BaseModel):
    provider: str = ""
    channel_id: str | None = Field(default=None, alias="channelId")
    upstream_model: str = Field(alias="upstreamModel")


class SaveFeatureModelsBody(BaseModel):
    models: dict[str, FeatureModelMappingBody] = Field(default_factory=dict)
    merge: bool = False


class MediaModelConfigBody(BaseModel):
    provider: str
    channel_id: str | None = Field(default=None, alias="channelId")
    upstream_model: str | None = Field(default=None, alias="upstreamModel")
    media_type: str | None = Field(default=None, alias="mediaType")
    label: str | None = None
    enabled: bool = True
    sort_order: int = Field(default=100, alias="sortOrder")
    config: dict[str, Any] = Field(default_factory=dict)


class SaveMediaModelsBody(BaseModel):
    new_api_base_url: str | None = Field(default=None, alias="newApiBaseUrl")
    database: NewApiDatabaseBody | None = None
    models: dict[str, MediaModelConfigBody] = Field(default_factory=dict)
    replace_catalog: bool | None = Field(default=None, alias="replaceCatalog")


class SaveEmbeddingModelBody(BaseModel):
    new_api_base_url: str | None = Field(default=None, alias="newApiBaseUrl")
    database: NewApiDatabaseBody | None = None
    provider: str
    channel_id: str | None = Field(default=None, alias="channelId")
    upstream_model: str = Field(alias="upstreamModel")
    dimension: int
    batch_size: int | None = Field(default=None, alias="batchSize")
    send_dimensions: bool = Field(default=True, alias="sendDimensions")


def _permission_error(exc: PermissionError) -> HTTPException:
    return HTTPException(status_code=403, detail=str(exc))


def _get_provisioner_config_from_request(
    new_api_base_url: str | None,
    database: NewApiDatabaseBody | None,
):
    if new_api_base_url is None and database is None:
        return get_provisioner_config()
    return get_provisioner_config(
        new_api_base_url,
        sql_dsn=database.sql_dsn if database else None,
        sqlite_path=database.sqlite_path if database else None,
        admin_username=database.admin_username if database else None,
    )


def _save_request_database_config(
    cfg,
    database: NewApiDatabaseBody | None,
) -> None:
    if database is None:
        return
    save_newapi_database_config(
        sql_dsn=cfg.sql_dsn,
        sqlite_path=cfg.sqlite_path,
        admin_username=cfg.admin_username,
    )


def _setup_credentials_from_request(body: NewApiInitBody) -> NewApiSetupCredentials:
    username = (body.setup_username or "").strip()
    if not username and body.database and body.database.admin_username:
        username = body.database.admin_username.strip()
    return NewApiSetupCredentials(
        username=username,
        password=body.setup_password or "",
        confirm_password=body.setup_confirm_password or "",
        self_use_mode_enabled=True,
        demo_site_enabled=False,
    )


def _build_channel_payload_from_spec(
    spec: ChannelSpec | CreateChannelBody,
) -> dict[str, Any]:
    saved_channel = get_newapi_provider_channel(spec.provider) or {}
    return build_channel_payload(
        provider=spec.provider,
        channel_type=spec.type or int(saved_channel.get("type") or 0) or None,
        name=spec.name,
        upstream_key=spec.upstream_key or saved_channel.get("upstreamKey", ""),
        model_mapping=spec.model_mapping,
        group=spec.group,
        priority=(
            int(saved_channel.get("priority") or 0)
            if spec.priority is None
            else spec.priority
        ),
        weight=spec.weight,
        base_url=spec.base_url or saved_channel.get("baseUrl", ""),
        test_model=spec.test_model,
        other_settings=spec.settings or saved_channel.get("settings", {}),
    )


def _try_newapi_admin_config(
    new_api_base_url: str | None = None,
    database: NewApiDatabaseBody | None = None,
) -> tuple[Any, str] | None:
    if not provisioner_enabled():
        return None
    has_explicit_target = bool(
        (new_api_base_url or "").strip() or database is not None
    )
    if not has_explicit_target and is_direct_multi_channel_mode():
        return None
    cfg = _get_provisioner_config_from_request(new_api_base_url, database)
    try:
        admin = ensure_admin_access_token(cfg)
    except Exception:
        if not has_explicit_target:
            return None
        raise
    return cfg, admin


def _build_media_model_channel_specs(
    models: dict[str, MediaModelConfigBody],
    *,
    allow_empty: bool = False,
) -> tuple[list[ChannelSpec], dict[str, dict[str, Any]]]:
    if not models:
        if allow_empty:
            return [], {}
        raise ValueError("models must be a non-empty JSON object")

    grouped: dict[str, dict[str, str]] = {}
    normalized: dict[str, dict[str, Any]] = {}
    for raw_model, item in models.items():
        model = str(raw_model or "").strip()
        if not model:
            raise ValueError("models contains an empty model name")
        if model in OFFICIAL_ONLY_MEDIA_MODEL_NAMES:
            raise ValueError(f"media model {model} is official-channel only")
        channel_id = str(item.channel_id or "").strip().lower()
        provider = str(item.provider or "").strip().lower()
        if channel_id and not provider:
            matched_channel = get_newapi_provider_channel(channel_id)
            if matched_channel:
                provider = matched_channel["provider"]
        if not provider:
            raise ValueError(f"provider is required for media model {model}")
        upstream_model = (item.upstream_model or "").strip() or model
        media_type = str(item.media_type or "").strip().lower()
        if not media_type:
            if model in {"LingShan-G2", "LingShan-NB-2"} or model.startswith(
                "seedream-"
            ):
                media_type = "image"
            elif model in {"index-tts-2", "LingShan-MU-11"}:
                media_type = "audio"
            else:
                media_type = "video"
        if media_type not in MEDIA_MODEL_CATALOG_TYPES:
            raise ValueError(f"invalid mediaType for media model {model}")
        model_config = dict(item.config)
        if media_type in MEDIA_MODEL_CATALOG_TYPES:
            model_config.setdefault("request", default_media_model_request(media_type))
            validate_media_model_catalog_config(model_config, media_type)
        grouped.setdefault(provider, {})[model] = upstream_model
        normalized_entry: dict[str, Any] = {
            "provider": provider,
            "upstreamModel": "" if upstream_model == model else upstream_model,
            "mediaType": media_type,
            "label": str(item.label or model).strip() or model,
            "enabled": bool(item.enabled),
            "sortOrder": int(item.sort_order),
            "config": model_config,
        }
        if channel_id:
            normalized_entry["channelId"] = channel_id
        normalized[model] = normalized_entry

    specs = [
        ChannelSpec(
            provider=provider,
            type=63 if provider == "comfyui" else None,
            modelMapping=mapping,
        )
        for provider, mapping in grouped.items()
    ]
    return specs, normalized


def _build_embedding_model_channel_spec(
    body: SaveEmbeddingModelBody,
) -> tuple[ChannelSpec, dict[str, Any]]:
    channel_id = str(body.channel_id or "").strip().lower()
    provider = str(body.provider or "").strip().lower()
    if channel_id and not provider:
        matched_channel = get_newapi_provider_channel(channel_id)
        if matched_channel:
            provider = matched_channel["provider"]
    upstream_model = str(body.upstream_model or "").strip()
    dimension = int(body.dimension)
    batch_size = int(body.batch_size or 0)
    if not provider:
        raise ValueError("provider is required for embedding model")
    if not upstream_model:
        raise ValueError("upstreamModel is required for embedding model")
    if dimension <= 0:
        raise ValueError("dimension must be positive")
    if body.batch_size is not None and batch_size <= 0:
        raise ValueError("batchSize must be positive")
    normalized: dict[str, Any] = {
        "provider": provider,
        "upstreamModel": upstream_model,
        "dimension": dimension,
        # Kept in the response/config schema for compatibility with older
        # clients. Runtime request behavior is controlled by the internal
        # EmbeddingModelSpec, not by this user-supplied field.
        "sendDimensions": True,
        "internalModel": "DC-cognee-embedding",
    }
    if channel_id:
        normalized["channelId"] = channel_id
    if batch_size > 0:
        normalized["batchSize"] = batch_size
    matched_key = ""
    matched_base_url = ""
    if channel_id:
        matched_channel = get_newapi_provider_channel(channel_id)
        if matched_channel:
            matched_key = matched_channel.get("upstreamKey", "") or ""
            matched_base_url = matched_channel.get("baseUrl", "") or ""
    return (
        ChannelSpec(
            provider=provider,
            upstreamKey=matched_key or None,
            baseUrl=matched_base_url or None,
            modelMapping={"DC-cognee-embedding": upstream_model},
        ),
        normalized,
    )


def _mask_sent_channel_payload(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        **payload,
        "channel": {
            **payload["channel"],
            "key": mask_token(payload["channel"]["key"]),
        },
    }


def _media_relay_status() -> dict[str, Any]:
    return build_media_relay_status(
        env_provider=app_config.MEDIA_RELAY_PROVIDER,
        env_ttl_seconds=app_config.MEDIA_RELAY_TTL_SECONDS,
        env_endpoint=app_config.OSS_RELAY_ENDPOINT,
        env_bucket=app_config.OSS_RELAY_BUCKET,
        env_access_key_id=app_config.OSS_RELAY_AK,
        env_access_key_secret=app_config.OSS_RELAY_SK,
        env_cloud_name=app_config.CLOUDINARY_RELAY_CLOUD_NAME,
        env_cloudinary_api_key=app_config.CLOUDINARY_RELAY_API_KEY,
        env_cloudinary_api_secret=app_config.CLOUDINARY_RELAY_API_SECRET,
        env_cloudinary_folder=app_config.CLOUDINARY_RELAY_FOLDER,
    )


def _provisioner_status() -> dict[str, Any]:
    if is_ce_effective():
        return build_provisioner_status()
    return {
        "enabled": False,
        "adminBaseUrl": "",
        "dbConfigured": False,
        "database": {
            "configured": False,
            "available": False,
            "source": "unavailable",
        },
        "adminUsername": "",
        "relayTokenName": "",
        "providers": {},
        "providerChannels": [],
        "mediaModels": {},
        "embeddingModel": {},
        "relayBaseUrl": "",
    }


@router.get("/config")
async def get_model_gateway_config() -> dict[str, Any]:
    return {
        "ok": True,
        "data": {
            **build_model_gateway_status(
                official_base_url=app_config.OFFICIAL_NEWAPI_BASE_URL,
                official_api_key=app_config.NEWAPI_API_KEY,
            ),
            "provisioner": _provisioner_status(),
            "mediaRelay": _media_relay_status(),
        },
    }


@router.get("/probe")
async def probe_saved_model_gateway() -> dict[str, Any]:
    """Connection self-check for the saved gateway (P0-1).

    Called by the frontend on app startup and when settings open. Probes
    the saved gateway with a cheap auth-only GET /v1/models — never a
    generation — so a dead key is surfaced before the user waits on a
    failed generation. Response shape is the frontend contract; do not
    change it: ``{"ok": true, "data": {"status", "model", "message"}}``
    with status ``ok`` | ``auth_invalid`` | ``unreachable`` |
    ``unconfigured``.
    """
    llm = get_effective_llm_config()
    if not llm.base_url or not llm.api_key:
        msg = lmsg(
            "settings.gateway.probe.unconfigured",
            "未配置模型网关，请先在设置中配置网关",
        )
        return {
            "ok": True,
            "data": {
                "status": "unconfigured",
                "model": None,
                "message": message_text(msg),
                "message_code": msg.code,
            },
        }
    probe_kwargs: dict[str, Any] = {"model": llm.model}
    proxy_mode = getattr(llm, "proxy_mode", None)
    if proxy_mode:
        probe_kwargs["proxy_mode"] = proxy_mode
    result = await asyncio.to_thread(
        probe_model_gateway,
        llm.base_url,
        llm.api_key,
        **probe_kwargs,
    )
    return {"ok": True, "data": result}


def _require_ce_media_catalog_management() -> None:
    if not is_ce_effective():
        raise PermissionError("official media catalog management is only available in CE")


@router.get("/official/media-catalog")
async def get_official_media_catalog_status() -> dict[str, Any]:
    try:
        _require_ce_media_catalog_management()
    except PermissionError as exc:
        raise _permission_error(exc) from exc
    status = get_official_media_catalog_update_status()
    # ``source`` in the update status is the bundled-vs-remote origin of the
    # official catalog content; the selector contract instead distinguishes
    # the gateway's own models ("gateway") from the official catalog
    # ("bundled"), so the origin moves to ``catalogOrigin``.
    catalog_origin = str(status.get("source") or "bundled")
    bundled_entries = get_bundled_media_catalog_entries()
    bundled_label = "官方中继内置目录（与当前网关无关）"
    llm = get_effective_llm_config()
    if not llm.base_url or not llm.api_key or llm.is_brainclaw:
        # Official relay or nothing configured: the bundled catalog is the
        # only honest list.
        return {
            "ok": True,
            "data": {
                **status,
                "source": "bundled",
                "catalogOrigin": catalog_origin,
                "catalogLabel": bundled_label,
                "models": bundled_entries,
                "modelCount": len(bundled_entries),
                "fallback": False,
                "fallbackReason": "",
            },
        }
    host = urlparse(llm.base_url).hostname or llm.base_url
    entries, error = await asyncio.to_thread(
        build_gateway_media_catalog, llm.base_url, llm.api_key
    )
    if error is not None:
        # Gateway probe failed: fall back to the bundled catalog and say so,
        # instead of showing an empty or stale list as if it were live.
        return {
            "ok": True,
            "data": {
                **status,
                "source": "bundled",
                "catalogOrigin": catalog_origin,
                "catalogLabel": bundled_label,
                "models": bundled_entries,
                "modelCount": len(bundled_entries),
                "fallback": True,
                "fallbackReason": error,
            },
        }
    return {
        "ok": True,
        "data": {
            **status,
            "source": "gateway",
            "catalogOrigin": catalog_origin,
            "catalogLabel": f"当前网关模型（来自 {host}）",
            "models": entries,
            "modelCount": len(entries),
            "fallback": False,
            "fallbackReason": "",
            "gatewayBaseUrl": llm.base_url,
        },
    }


@router.post("/official/media-catalog/preferences")
async def save_official_media_catalog_preferences(
    body: OfficialMediaCatalogPreferencesBody,
) -> dict[str, Any]:
    try:
        _require_ce_media_catalog_management()
        status = save_official_media_catalog_auto_update(body.auto_update)
    except PermissionError as exc:
        raise _permission_error(exc) from exc
    return {"ok": True, "data": status}


@router.post("/official/media-catalog/check")
async def check_official_media_catalog() -> dict[str, Any]:
    try:
        _require_ce_media_catalog_management()
        updated, status = await check_official_media_catalog_update()
    except PermissionError as exc:
        raise _permission_error(exc) from exc
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"ok": True, "data": {**status, "updated": updated}}


@router.post("/official/enable")
async def enable_official_gateway() -> dict[str, Any]:
    try:
        require_ce_edition_management()
    except PermissionError as exc:
        raise _permission_error(exc) from exc
    status = build_model_gateway_status(
        official_base_url=app_config.OFFICIAL_NEWAPI_BASE_URL,
        official_api_key=app_config.NEWAPI_API_KEY,
    )
    if not status["official"]["configured"]:
        raise HTTPException(
            status_code=400,
            detail="official NewAPI gateway is not configured",
        )
    set_model_gateway_mode(MODE_OFFICIAL)
    runtime = _refresh_runtime_after_gateway_write()
    return {
        "ok": True,
        "data": build_model_gateway_status(
            official_base_url=app_config.OFFICIAL_NEWAPI_BASE_URL,
            official_api_key=app_config.NEWAPI_API_KEY,
        ),
        "runtime": runtime,
    }


@router.post("/custom/enable")
async def enable_custom_gateway() -> dict[str, Any]:
    try:
        require_ce_edition_management()
    except PermissionError as exc:
        raise _permission_error(exc) from exc
    status = build_model_gateway_status(
        official_base_url=app_config.OFFICIAL_NEWAPI_BASE_URL,
        official_api_key=app_config.NEWAPI_API_KEY,
    )
    if not status["custom"]["configured"]:
        raise HTTPException(
            status_code=400, detail="local NewAPI gateway is not configured"
        )
    set_model_gateway_mode(MODE_CUSTOM)
    runtime = _refresh_runtime_after_gateway_write()
    return {
        "ok": True,
        "data": build_model_gateway_status(
            official_base_url=app_config.OFFICIAL_NEWAPI_BASE_URL,
            official_api_key=app_config.NEWAPI_API_KEY,
        ),
        "runtime": runtime,
    }


@router.post("/hybrid/enable")
async def enable_hybrid_gateway() -> dict[str, Any]:
    try:
        require_ce_edition_management()
    except PermissionError as exc:
        raise _permission_error(exc) from exc
    status = build_model_gateway_status(
        official_base_url=app_config.OFFICIAL_NEWAPI_BASE_URL,
        official_api_key=app_config.NEWAPI_API_KEY,
    )
    if not status["official"]["configured"] or not status["custom"]["configured"]:
        raise HTTPException(
            status_code=400,
            detail="local and official NewAPI gateways must both be configured",
        )
    set_model_gateway_mode(MODE_HYBRID)
    runtime = _refresh_runtime_after_gateway_write()
    return {
        "ok": True,
        "data": build_model_gateway_status(
            official_base_url=app_config.OFFICIAL_NEWAPI_BASE_URL,
            official_api_key=app_config.NEWAPI_API_KEY,
        ),
        "runtime": runtime,
    }


@router.post("/official/config")
async def save_official_gateway_config(body: OfficialGatewayBody) -> dict[str, Any]:
    try:
        require_ce_edition_management()
    except PermissionError as exc:
        raise _permission_error(exc) from exc
    api_key = normalize_api_key(body.new_api_api_key)
    if not api_key:
        raise HTTPException(status_code=400, detail="newApiApiKey is required")
    save_official_newapi_key(
        api_key=api_key, base_url=body.new_api_base_url or "", activate=True
    )
    # Probe the gateway now so a bad model is caught at save time, not at
    # generation time. The probe is best-effort: a temporarily unreachable
    # gateway never blocks saving, it only reports ok=False and the UI
    # warns. A resolved model is stored so text routes use a model that
    # actually exists on this gateway.
    test_result = test_official_gateway(
        body.new_api_base_url or "",
        api_key,
        text_model=(body.text_model or "").strip() or None,
    )
    if test_result["ok"] and test_result.get("model"):
        if test_result.get("brainclaw"):
            save_official_text_model("")
        else:
            save_official_text_model(str(test_result["model"]))
    runtime = _refresh_runtime_after_gateway_write()
    data = build_model_gateway_status(
        official_base_url=app_config.OFFICIAL_NEWAPI_BASE_URL,
        official_api_key=app_config.NEWAPI_API_KEY,
    )
    data["test"] = test_result
    return {
        "ok": True,
        "data": data,
        "runtime": runtime,
    }


@router.post("/agent/config")
async def save_agent_gateway_config(body: AgentLlmConfigBody) -> dict[str, Any]:
    """Save the CE Agent route independently from media gateway selection."""
    try:
        require_ce_edition_management()
    except PermissionError as exc:
        raise _permission_error(exc) from exc
    if body.mode not in {AGENT_LLM_MODE_INHERIT, AGENT_LLM_MODE_THIRD_PARTY}:
        raise HTTPException(status_code=400, detail="unsupported Agent LLM mode")

    if body.mode == AGENT_LLM_MODE_THIRD_PARTY:
        settings = get_model_gateway_settings()
        saved_base_url = normalize_relay_base_url(
            settings.get("agent_llm_base_url", "")
        )
        base_url = normalize_relay_base_url(body.base_url or saved_base_url)
        api_key = normalize_api_key(body.api_key)
        model = str(body.model or settings.get("agent_llm_model", "")).strip()
        endpoint_changed = bool(body.base_url) and base_url != saved_base_url
        has_saved_key = bool(normalize_api_key(settings.get("agent_llm_api_key", "")))
        if not base_url:
            raise HTTPException(status_code=400, detail="baseUrl is required")
        if not model:
            raise HTTPException(status_code=400, detail="model is required")
        if not api_key and (not has_saved_key or endpoint_changed):
            raise HTTPException(status_code=400, detail="apiKey is required")
        save_agent_llm_config(
            mode=body.mode,
            base_url=base_url,
            api_key=api_key,
            model=model,
        )
    else:
        save_agent_llm_config(mode=body.mode)

    runtime = _refresh_runtime_after_gateway_write()
    return {
        "ok": True,
        "data": build_model_gateway_status(
            official_base_url=app_config.OFFICIAL_NEWAPI_BASE_URL,
            official_api_key=app_config.NEWAPI_API_KEY,
        ),
        "runtime": runtime,
    }


@router.post("/reasoning")
async def save_reasoning_config(body: LlmReasoningConfigBody) -> dict[str, Any]:
    """Save default and/or per-feature LLM thinking levels for CE."""
    try:
        require_ce_edition_management()
    except PermissionError as exc:
        raise _permission_error(exc) from exc
    if body.default_effort is None and body.feature_efforts is None:
        raise HTTPException(
            status_code=400,
            detail="defaultEffort or featureEfforts is required",
        )
    try:
        save_llm_reasoning_settings(
            default_effort=body.default_effort,
            feature_efforts=body.feature_efforts,
            replace_features=body.replace_features,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    runtime = _refresh_runtime_after_gateway_write()
    return {
        "ok": True,
        "data": build_model_gateway_status(
            official_base_url=app_config.OFFICIAL_NEWAPI_BASE_URL,
            official_api_key=app_config.NEWAPI_API_KEY,
        ),
        "runtime": runtime,
    }


@router.post("/custom/brainclaw/config")
async def save_custom_brainclaw_config(
    body: BrainClawGatewayBody,
) -> dict[str, Any]:
    """Save the BrainClaw endpoint for Custom mode (does not switch the active mode)."""
    try:
        require_ce_edition_management()
    except PermissionError as exc:
        raise _permission_error(exc) from exc
    current = build_model_gateway_status(
        official_base_url=app_config.OFFICIAL_NEWAPI_BASE_URL,
        official_api_key=app_config.NEWAPI_API_KEY,
    )
    api_key = normalize_api_key(body.new_api_api_key)
    base_url = normalize_relay_base_url(body.new_api_base_url)
    # A custom endpoint must carry its own key. The previous condition accepted
    # a non-empty apiKeyPreview as proof one existed, but the preview falls back
    # to the official key — so saving a custom URL with an empty key was
    # accepted, and every later request sent the official RelayClaw credential
    # to that host.
    from novelvideo.model_gateway_settings import _is_official_relay_url

    target_is_official = _is_official_relay_url(base_url or current["brainclaw"]["baseUrl"])
    has_dedicated_key = bool(current["brainclaw"].get("dedicatedKeyConfigured"))
    if not api_key and not has_dedicated_key and not target_is_official:
        raise HTTPException(
            status_code=400,
            detail="newApiApiKey is required for a custom BrainClaw endpoint")
    if not api_key and not current["brainclaw"]["apiKeyPreview"]:
        raise HTTPException(status_code=400, detail="newApiApiKey is required")
    if body.new_api_base_url is not None and not base_url:
        raise HTTPException(status_code=400, detail="newApiBaseUrl is required")
    save_relayclaw_brainclaw_key(
        api_key=api_key,
        base_url=base_url,
    )
    runtime = _refresh_runtime_after_gateway_write()
    return {
        "ok": True,
        "data": build_model_gateway_status(
            official_base_url=app_config.OFFICIAL_NEWAPI_BASE_URL,
            official_api_key=app_config.NEWAPI_API_KEY,
        ),
        "runtime": runtime,
    }


@router.post("/custom/brainclaw/enable")
async def enable_custom_brainclaw() -> dict[str, Any]:
    try:
        require_ce_edition_management()
    except PermissionError as exc:
        raise _permission_error(exc) from exc
    status = build_model_gateway_status(
        official_base_url=app_config.OFFICIAL_NEWAPI_BASE_URL,
        official_api_key=app_config.NEWAPI_API_KEY,
    )
    if not status["brainclaw"]["configured"]:
        raise HTTPException(
            status_code=400, detail="RelayClaw API key is not configured"
        )
    set_custom_llm_mode(CUSTOM_LLM_MODE_RELAYCLAW_BRAINCLAW)
    runtime = _refresh_runtime_after_gateway_write()
    return {
        "ok": True,
        "data": build_model_gateway_status(
            official_base_url=app_config.OFFICIAL_NEWAPI_BASE_URL,
            official_api_key=app_config.NEWAPI_API_KEY,
        ),
        "runtime": runtime,
    }


@router.post("/custom/llm-mode")
async def save_custom_llm_routing_mode(body: CustomLlmModeBody) -> dict[str, Any]:
    try:
        require_ce_edition_management()
    except PermissionError as exc:
        raise _permission_error(exc) from exc
    if body.mode not in {
        CUSTOM_LLM_MODE_RELAYCLAW_BRAINCLAW,
        CUSTOM_LLM_MODE_ADVANCED,
    }:
        raise HTTPException(status_code=400, detail="unsupported custom LLM mode")
    if body.mode == CUSTOM_LLM_MODE_RELAYCLAW_BRAINCLAW:
        status = build_model_gateway_status(
            official_base_url=app_config.OFFICIAL_NEWAPI_BASE_URL,
            official_api_key=app_config.NEWAPI_API_KEY,
        )
        if not status["brainclaw"]["configured"]:
            raise HTTPException(
                status_code=400, detail="RelayClaw API key is not configured"
            )
    set_custom_llm_mode(body.mode)
    runtime = _refresh_runtime_after_gateway_write()
    return {
        "ok": True,
        "data": build_model_gateway_status(
            official_base_url=app_config.OFFICIAL_NEWAPI_BASE_URL,
            official_api_key=app_config.NEWAPI_API_KEY,
        ),
        "runtime": runtime,
    }


@router.post("/media-relay/config")
async def save_media_relay_settings(body: MediaRelayConfigBody) -> dict[str, Any]:
    try:
        require_ce_edition_management()
    except PermissionError as exc:
        raise _permission_error(exc) from exc
    provider = body.provider.strip().lower()
    if provider not in {"aliyun_oss", "cloudinary", "s3"}:
        raise HTTPException(status_code=400, detail="unsupported media relay provider")
    if body.ttl_seconds <= 0:
        raise HTTPException(status_code=400, detail="ttlSeconds must be positive")
    if provider == "s3" and body.ttl_seconds > 604800:
        raise HTTPException(status_code=400, detail="S3 ttlSeconds must not exceed 604800")
    current = get_effective_media_relay_config(
        env_provider=app_config.MEDIA_RELAY_PROVIDER,
        env_ttl_seconds=app_config.MEDIA_RELAY_TTL_SECONDS,
        env_endpoint=app_config.OSS_RELAY_ENDPOINT,
        env_bucket=app_config.OSS_RELAY_BUCKET,
        env_access_key_id=app_config.OSS_RELAY_AK,
        env_access_key_secret=app_config.OSS_RELAY_SK,
        env_cloud_name=app_config.CLOUDINARY_RELAY_CLOUD_NAME,
        env_cloudinary_api_key=app_config.CLOUDINARY_RELAY_API_KEY,
        env_cloudinary_api_secret=app_config.CLOUDINARY_RELAY_API_SECRET,
        env_cloudinary_folder=app_config.CLOUDINARY_RELAY_FOLDER,
    )

    def merge_field(value: str | None, saved: str, *, secret: bool = False) -> str:
        if value is None:
            return saved
        normalized = value.strip()
        if secret and not normalized:
            return saved
        return normalized

    endpoint = merge_field(body.endpoint, current.endpoint)
    bucket = merge_field(body.bucket, current.bucket)
    access_key_id = merge_field(body.access_key_id, current.access_key_id, secret=True)
    access_key_secret = merge_field(
        body.access_key_secret, current.access_key_secret, secret=True
    )
    cloud_name = merge_field(body.cloud_name, current.cloud_name)
    cloudinary_api_key = merge_field(
        body.cloudinary_api_key, current.cloudinary_api_key, secret=True
    )
    cloudinary_api_secret = merge_field(
        body.cloudinary_api_secret, current.cloudinary_api_secret, secret=True
    )
    cloudinary_folder = merge_field(
        body.cloudinary_folder, current.cloudinary_folder
    ).strip("/")
    s3_endpoint = merge_field(body.s3_endpoint, current.s3_endpoint)
    s3_bucket = merge_field(body.s3_bucket, current.s3_bucket)
    s3_access_key_id = merge_field(body.s3_access_key_id, current.s3_access_key_id, secret=True)
    s3_access_key_secret = merge_field(
        body.s3_access_key_secret, current.s3_access_key_secret, secret=True
    )
    s3_region = merge_field(body.s3_region, current.s3_region)
    s3_path_style = current.s3_path_style if body.s3_path_style is None else body.s3_path_style
    if provider == "cloudinary":
        required = {
            "cloudName": cloud_name,
            "apiKey": cloudinary_api_key,
            "apiSecret": cloudinary_api_secret,
        }
    elif provider == "s3":
        required = {
            "s3Endpoint": s3_endpoint,
            "s3Bucket": s3_bucket,
            "s3AccessKeyId": s3_access_key_id,
            "s3AccessKeySecret": s3_access_key_secret,
            "s3Region": s3_region,
        }
    else:
        required = {
            "endpoint": endpoint,
            "bucket": bucket,
            "accessKeyId": access_key_id,
            "accessKeySecret": access_key_secret,
        }
    missing = [name for name, value in required.items() if not value]
    if missing:
        raise HTTPException(
            status_code=400, detail=f"missing fields: {', '.join(missing)}"
        )
    from novelvideo.model_gateway_settings import EffectiveMediaRelayConfig
    from novelvideo.storage.media_errors import MediaStorageUnavailable
    from novelvideo.storage.media_preflight import verify_media_storage

    candidate = EffectiveMediaRelayConfig(
        source="database",
        provider=provider,
        ttl_seconds=body.ttl_seconds,
        endpoint=endpoint,
        bucket=bucket,
        access_key_id=access_key_id,
        access_key_secret=access_key_secret,
        cloud_name=cloud_name,
        cloudinary_api_key=cloudinary_api_key,
        cloudinary_api_secret=cloudinary_api_secret,
        cloudinary_folder=cloudinary_folder,
        s3_endpoint=s3_endpoint,
        s3_bucket=s3_bucket,
        s3_access_key_id=s3_access_key_id,
        s3_access_key_secret=s3_access_key_secret,
        s3_region=s3_region,
        s3_path_style=s3_path_style,
    )
    try:
        await asyncio.to_thread(verify_media_storage, candidate, force=True)
    except MediaStorageUnavailable as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    save_media_relay_config(
        provider=provider,
        ttl_seconds=body.ttl_seconds,
        endpoint=endpoint,
        bucket=bucket,
        access_key_id=access_key_id,
        access_key_secret=access_key_secret,
        cloud_name=cloud_name,
        cloudinary_api_key=cloudinary_api_key,
        cloudinary_api_secret=cloudinary_api_secret,
        cloudinary_folder=cloudinary_folder,
        s3_endpoint=s3_endpoint,
        s3_bucket=s3_bucket,
        s3_access_key_id=s3_access_key_id,
        s3_access_key_secret=s3_access_key_secret,
        s3_region=s3_region,
        s3_path_style=s3_path_style,
    )
    return {"ok": True, "data": _media_relay_status()}


@router.post("/custom/newapi/init")
async def init_custom_newapi(body: NewApiInitBody = NewApiInitBody()) -> dict[str, Any]:
    try:
        require_ce_gateway_management()
        cfg = _get_provisioner_config_from_request(body.new_api_base_url, body.database)
        setup_status = ensure_newapi_setup(cfg, _setup_credentials_from_request(body))
        admin = ensure_admin_access_token(cfg)
        token_name = (
            body.token_name or cfg.relay_token_name
        ).strip() or cfg.relay_token_name
        token = create_or_reuse_relay_token(
            cfg,
            admin,
            name=token_name,
            group=body.group,
            unlimited_quota=body.unlimited_quota,
            remain_quota=body.remain_quota,
            expired_time=body.expired_time,
            reuse_existing=body.reuse_existing,
        )
        relay_base_url = normalize_relay_base_url(cfg.admin_base_url)
        save_custom_newapi_gateway(
            base_url=relay_base_url,
            api_key=token["key"],
            admin_base_url=cfg.admin_base_url,
            token_name=str(token["name"]),
            token_id=token["tokenId"],
            activate=True,
        )
        _save_request_database_config(cfg, body.database)
        runtime = _refresh_runtime_after_gateway_write()
    except PermissionError as exc:
        raise _permission_error(exc) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    return {
        "ok": True,
        "data": {
            "mode": "custom",
            "newApiAdminBaseUrl": cfg.admin_base_url,
            "newApiBaseUrl": relay_base_url,
            "adminUserId": admin.admin_user_id,
            "adminUsername": admin.admin_username,
            "adminTokenCreated": admin.token_created,
            "adminTokenPreview": mask_token(admin.access_token),
            "newApiSetup": {
                "initialized": setup_status.initialized,
                "rootInitialized": setup_status.root_initialized,
                "databaseType": setup_status.database_type,
                "setupPerformed": setup_status.setup_performed,
                "alreadyInitialized": setup_status.already_initialized,
            },
            "relayToken": {
                "created": bool(token["created"]),
                "tokenId": token["tokenId"],
                "name": token["name"],
                "keyPreview": token["keyPreview"],
            },
            "database": build_provisioner_status()["database"],
            "effective": build_model_gateway_status(
                official_base_url=app_config.OFFICIAL_NEWAPI_BASE_URL,
                official_api_key=app_config.NEWAPI_API_KEY,
            )["effective"],
            "runtime": runtime,
        },
    }


@router.post("/custom/newapi/provider-channels")
@router.put("/custom/newapi/provider-channels")
async def save_custom_newapi_provider_channels(
    body: SaveProviderChannelsBody,
    request: Request,
) -> dict[str, Any]:
    try:
        require_ce_edition_management()
        requested_providers = {
            str(channel.provider or "").strip().lower() for channel in body.channels
        }
        if "comfyui" in requested_providers:
            await _require_comfyui_management(request)
        saved = save_newapi_provider_channels(
            [
                {
                    "id": channel.id,
                    "provider": channel.provider,
                    "name": channel.name or "",
                    "type": channel.type or 0,
                    "upstreamKey": channel.upstream_key or "",
                    "clearKey": bool(channel.clear_key),
                    "baseUrl": channel.base_url or "",
                    "priority": channel.priority,
                    "settings": channel.settings,
                }
                for channel in body.channels
            ],
            preserve_unmentioned=body.preserve_unmentioned,
        )
        comfyui_channels = [
            channel
            for channel in saved
            if channel["provider"] == "comfyui" and "comfyui" in requested_providers
        ]
        if comfyui_channels:
            payloads = []
            existing_media_mappings = get_newapi_media_model_mappings()
            media_mappings = {
                model: mapping
                for model, mapping in existing_media_mappings.items()
                if mapping.get("provider") != "comfyui"
            }
            for channel in comfyui_channels:
                models, workflow_ids = parse_comfyui_channel_workflows(
                    channel["settings"]
                )
                model_mapping = {model: model for model in models}
                payload = build_channel_payload(
                    provider="comfyui",
                    channel_type=channel.get("type") or 63,
                    upstream_key=channel["upstreamKey"],
                    model_mapping=model_mapping,
                    base_url=channel["baseUrl"],
                    priority=channel.get("priority", 0),
                    other_settings=channel["settings"],
                )
                payloads.append(payload)
                for model in model_mapping:
                    previous = existing_media_mappings.get(model, {})
                    media_mappings[model] = {
                        "provider": "comfyui",
                        "upstreamModel": "",
                        "mediaType": previous.get("mediaType", "video"),
                        "label": previous.get("label", model),
                        "enabled": previous.get("enabled", True),
                        "sortOrder": previous.get("sortOrder", 100),
                        "config": _comfyui_media_model_config(
                            model,
                            previous.get("config"),
                            workflow_ids=workflow_ids,
                        ),
                    }
            if provisioner_enabled() and not is_direct_multi_channel_mode():
                await _sync_comfyui_channels(payloads)
            save_newapi_media_model_mappings(media_mappings)
        elif not provisioner_enabled():
            set_direct_multi_channel_mode(True)
        media_models = get_newapi_media_model_mappings()
        embedding_model = get_newapi_embedding_model_config()
        feature_models = get_feature_model_mappings()
        _refresh_runtime_after_gateway_write()
    except HTTPException:
        raise
    except (TimeoutError, httpx.TimeoutException) as exc:
        raise HTTPException(504, detail="NewAPI ComfyUI synchronization timed out") from exc
    except PermissionError as exc:
        raise _permission_error(exc) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    return {
        "ok": True,
        "data": {
            "channels": build_newapi_provider_channels_status(),
            "mediaModels": media_models,
            "embeddingModel": embedding_model or None,
            "featureModels": feature_models,
        },
    }


@router.delete("/custom/newapi/comfyui")
async def clear_custom_newapi_comfyui(request: Request) -> dict[str, Any]:
    try:
        require_ce_edition_management()
        await _require_comfyui_management(request)
        deleted: Any = None
        if provisioner_enabled() and not is_direct_multi_channel_mode():
            deleted = await _delete_comfyui_channel()
        channels = save_newapi_provider_channels(
            [
                channel
                for channel in get_newapi_provider_channels()
                if channel["provider"] != "comfyui"
            ]
        )
        mappings = save_newapi_media_model_mappings(
            {
                model: mapping
                for model, mapping in get_newapi_media_model_mappings().items()
                if mapping.get("provider") != "comfyui"
            }
        )
        runtime = _refresh_runtime_after_gateway_write()
        return {
            "ok": True,
            "data": {
                "channelDeleted": deleted,
                "channels": channels,
                "mediaModels": mappings,
                "runtime": runtime,
            },
        }
    except HTTPException:
        raise
    except (TimeoutError, httpx.TimeoutException) as exc:
        raise HTTPException(504, detail="NewAPI ComfyUI synchronization timed out") from exc
    except PermissionError as exc:
        raise _permission_error(exc) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@router.get("/custom/newapi/channel-types")
async def get_custom_newapi_channel_types() -> dict[str, Any]:
    try:
        require_ce_edition_management()
        if not provisioner_enabled():
            items = list_builtin_channel_types()
        else:
            cfg = get_provisioner_config()
            try:
                items = await asyncio.to_thread(
                    lambda: curate_channel_types(
                        list_channel_types(cfg, ensure_admin_access_token(cfg))
                    )
                )
            except Exception:
                items = list_builtin_channel_types()
    except PermissionError as exc:
        raise _permission_error(exc) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"ok": True, "data": {"items": items}}


@router.post("/custom/channel-models")
async def get_custom_direct_channel_models(
    body: DirectChannelModelsBody,
) -> dict[str, Any]:
    try:
        require_ce_edition_management()
    except PermissionError as exc:
        raise _permission_error(exc) from None
    try:
        fetch_kwargs: dict[str, Any] = {
            "channel_id": body.channel_id or "",
            "provider": body.provider or "",
            "base_url": body.base_url or "",
            "api_key": body.api_key or "",
        }
        if body.proxy_mode is not None:
            fetch_kwargs["proxy_mode"] = body.proxy_mode
        models = await asyncio.to_thread(
            fetch_direct_channel_models,
            **fetch_kwargs,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    except Exception:
        raise HTTPException(
            status_code=502, detail="provider channel model discovery failed"
        ) from None
    return {
        "ok": True,
        "data": {
            "provider": body.provider or "",
            "channelId": body.channel_id or "",
            "models": models,
            "count": len(models),
        },
    }


@router.put("/custom/newapi/feature-models")
@router.post("/custom/newapi/feature-models")
async def save_custom_newapi_feature_models(
    body: SaveFeatureModelsBody,
) -> dict[str, Any]:
    try:
        require_ce_edition_management()
        saved = save_feature_model_mappings(
            {
                feature_id: {
                    "provider": item.provider,
                    "channelId": item.channel_id or "",
                    "upstreamModel": item.upstream_model,
                }
                for feature_id, item in body.models.items()
            },
            enable_direct_mode=True,
            merge=body.merge,
        )
        runtime = _refresh_runtime_after_gateway_write()
    except PermissionError as exc:
        raise _permission_error(exc) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    return {
        "ok": True,
        "data": {
            "featureModels": saved,
            "directMode": True,
        },
        "runtime": runtime,
    }


@router.post("/custom/newapi/provider-channel/models")
async def get_custom_newapi_provider_channel_models(
    body: ProviderChannelModelsBody,
) -> dict[str, Any]:
    try:
        require_ce_gateway_management()
    except PermissionError as exc:
        raise _permission_error(exc) from None
    provider = body.provider.strip().lower()
    if not provider:
        raise HTTPException(status_code=400, detail="provider is required")
    if body.type is not None and body.type <= 0:
        raise HTTPException(status_code=400, detail="type must be positive")

    def discover() -> dict[str, Any]:
        cfg = _get_provisioner_config_from_request(body.new_api_base_url, body.database)
        saved_channel = get_newapi_provider_channel(provider) or {}
        channel_type = body.type or int(saved_channel.get("type") or 0) or None
        admin = ensure_admin_access_token(cfg)
        return fetch_provider_channel_models(
            cfg, admin, provider=provider, channel_type=channel_type
        )

    try:
        data = await asyncio.to_thread(discover)
    except LookupError:
        raise HTTPException(
            status_code=404, detail="provider channel not found; save and sync it first"
        ) from None
    except httpx.TimeoutException:
        raise HTTPException(
            status_code=504, detail="NewAPI provider model discovery timed out"
        ) from None
    except Exception:
        # Configuration, admin-token checks and channel lookup can also contain
        # credentials in their exceptions. Keep all management failures opaque.
        raise HTTPException(
            status_code=502, detail="NewAPI provider model discovery failed"
        ) from None
    return {"ok": True, "data": data}


@router.post("/custom/newapi/provider-channel/sync")
async def sync_custom_newapi_provider_channel(
    body: SyncProviderChannelBody,
) -> dict[str, Any]:
    provider = str(body.provider or "").strip().lower()
    if not provider:
        raise HTTPException(status_code=400, detail="provider is required")
    try:
        require_ce_gateway_management()
        saved_channel = get_newapi_provider_channel(provider) or {}
        upstream_key = (body.upstream_key or "").strip() or saved_channel.get(
            "upstreamKey", ""
        )
        if not upstream_key:
            raise ValueError(f"upstreamKey is required for provider {provider}")
        base_url = (
            body.base_url
            if body.base_url is not None
            else saved_channel.get("baseUrl", "")
        )
        cfg = _get_provisioner_config_from_request(body.new_api_base_url, body.database)
        admin = ensure_admin_access_token(cfg)
        update_kwargs: dict[str, Any] = {
            "provider": provider,
            "upstream_key": upstream_key,
            "base_url": base_url,
        }
        saved_channel_type = int(saved_channel.get("type") or 0)
        if saved_channel_type > 0:
            update_kwargs["channel_type"] = saved_channel_type
        result = update_provider_channel_credentials(cfg, admin, **update_kwargs)
        saved = []
        if result.get("ok"):
            saved = save_newapi_provider_channels(
                [
                    {
                        "provider": provider,
                        "upstreamKey": upstream_key,
                        "baseUrl": base_url or "",
                    }
                ],
                preserve_unmentioned=True,
            )
    except PermissionError as exc:
        raise _permission_error(exc) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    sent_payload = result.get("sentPayload")
    return {
        "ok": result["ok"],
        "data": {
            "provider": provider,
            "channelId": result.get("channelId"),
            "httpStatus": result.get("httpStatus"),
            "newApiResponse": result.get("newApiResponse"),
            "sentPayload": (
                _mask_sent_channel_payload(sent_payload)
                if isinstance(sent_payload, dict) and "channel" in sent_payload
                else sent_payload
            ),
            "savedChannel": next(
                (
                    {
                        "provider": channel["provider"],
                        "configured": bool(channel["upstreamKey"]),
                        "upstreamKeyPreview": mask_token(channel["upstreamKey"]),
                        "baseUrl": channel["baseUrl"],
                    }
                    for channel in saved
                    if channel["provider"] == provider
                ),
                None,
            ),
        },
    }


@router.post("/custom/newapi/channels")
async def create_custom_newapi_channel(body: CreateChannelBody) -> dict[str, Any]:
    try:
        require_ce_gateway_management()
        cfg = _get_provisioner_config_from_request(body.new_api_base_url, body.database)
        admin = ensure_admin_access_token(cfg)
        payload = _build_channel_payload_from_spec(body)
        result = upsert_channel(cfg, admin, payload)
    except PermissionError as exc:
        raise _permission_error(exc) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    return {
        "ok": result["ok"],
        "data": {
            "newApiAdminBaseUrl": cfg.admin_base_url,
            "httpStatus": result["httpStatus"],
            "newApiResponse": result["newApiResponse"],
            "action": result.get("action"),
            "channelId": result.get("channelId"),
            "sentPayload": _mask_sent_channel_payload(
                result.get("sentPayload") or payload
            ),
        },
    }


@router.post("/custom/newapi/channels/batch")
async def create_custom_newapi_channels_batch(
    body: CreateChannelsBatchBody,
) -> dict[str, Any]:
    try:
        require_ce_edition_management()
        admin_ctx = _try_newapi_admin_config(body.new_api_base_url, body.database)
    except PermissionError as exc:
        raise _permission_error(exc) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    extracted_features: dict[str, dict[str, str]] = {}
    for channel in body.channels:
        for alias_model, upstream_model in channel.model_mapping.items():
            clean_alias = str(alias_model or "").strip()
            clean_upstream = str(upstream_model or "").strip()
            if clean_alias and clean_upstream:
                extracted_features[clean_alias] = {
                    "provider": str(channel.provider or "").strip().lower(),
                    "upstreamModel": clean_upstream,
                }

    if admin_ctx is None:
        try:
            saved_features = (
                save_feature_model_mappings(extracted_features, enable_direct_mode=True)
                if extracted_features
                else get_feature_model_mappings()
            )
            set_direct_multi_channel_mode(True)
            _refresh_runtime_after_gateway_write()
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        results = [
            {
                "index": index,
                "ok": True,
                "httpStatus": 200,
                "action": "direct",
                "channelId": None,
            }
            for index, _channel in enumerate(body.channels)
        ]
        return {
            "ok": True,
            "data": {
                "directMode": True,
                "featureModels": saved_features,
                "total": len(results),
                "succeeded": len(results),
                "failed": 0,
                "results": results,
            },
        }

    cfg, admin = admin_ctx
    results: list[dict[str, Any]] = []
    for index, channel in enumerate(body.channels):
        try:
            payload = _build_channel_payload_from_spec(channel)
            result = upsert_channel(cfg, admin, payload)
            item: dict[str, Any] = {
                "index": index,
                "ok": result["ok"],
                "httpStatus": result["httpStatus"],
                "newApiResponse": result["newApiResponse"],
                "action": result.get("action"),
                "channelId": result.get("channelId"),
                "sentPayload": _mask_sent_channel_payload(
                    result.get("sentPayload") or payload
                ),
            }
            if not result["ok"]:
                item["error"] = "NewAPI rejected channel creation"
            results.append(item)
        except Exception as exc:
            results.append(
                {
                    "index": index,
                    "ok": False,
                    "error": str(exc),
                }
            )

    succeeded = sum(1 for item in results if item["ok"])
    failed = len(results) - succeeded
    if failed == 0 and extracted_features:
        save_feature_model_mappings(extracted_features)
    return {
        "ok": failed == 0,
        "data": {
            "newApiAdminBaseUrl": cfg.admin_base_url,
            "total": len(results),
            "succeeded": succeeded,
            "failed": failed,
            "results": results,
        },
    }


@router.post("/custom/newapi/embedding-model")
async def save_custom_newapi_embedding_model(
    body: SaveEmbeddingModelBody,
) -> dict[str, Any]:
    try:
        require_ce_edition_management()
        spec, normalized_model = _build_embedding_model_channel_spec(body)
        admin_ctx = _try_newapi_admin_config(body.new_api_base_url, body.database)
    except PermissionError as exc:
        raise _permission_error(exc) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    if admin_ctx is None:
        set_direct_multi_channel_mode(True)
        saved = save_newapi_embedding_model_config(
            provider=normalized_model["provider"],
            upstream_model=normalized_model["upstreamModel"],
            dimension=normalized_model["dimension"],
            batch_size=normalized_model.get("batchSize"),
            send_dimensions=normalized_model["sendDimensions"],
            channel_id=normalized_model.get("channelId", ""),
        )
        _refresh_runtime_after_gateway_write()
        return {
            "ok": True,
            "data": {
                "directMode": True,
                "embeddingModel": saved,
                "result": {
                    "provider": spec.provider,
                    "ok": True,
                    "httpStatus": 200,
                    "action": "direct",
                },
            },
        }

    cfg, admin = admin_ctx
    try:
        payload = _build_channel_payload_from_spec(spec)
        result = upsert_channel(cfg, admin, payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    item: dict[str, Any] = {
        "provider": spec.provider,
        "ok": result["ok"],
        "httpStatus": result["httpStatus"],
        "newApiResponse": result["newApiResponse"],
        "action": result.get("action"),
        "channelId": result.get("channelId"),
        "sentPayload": _mask_sent_channel_payload(result.get("sentPayload") or payload),
    }
    if not result["ok"]:
        response = result.get("newApiResponse")
        message = ""
        if isinstance(response, dict):
            message = str(
                response.get("message") or response.get("error") or ""
            ).strip()
        item["error"] = message or "NewAPI rejected embedding model channel update"
        return {
            "ok": False,
            "data": {
                "newApiAdminBaseUrl": cfg.admin_base_url,
                "embeddingModel": {},
                "result": item,
            },
        }

    saved = save_newapi_embedding_model_config(
        provider=normalized_model["provider"],
        upstream_model=normalized_model["upstreamModel"],
        dimension=normalized_model["dimension"],
        batch_size=normalized_model.get("batchSize"),
        send_dimensions=normalized_model["sendDimensions"],
        channel_id=normalized_model.get("channelId", ""),
    )
    _refresh_runtime_after_gateway_write()
    return {
        "ok": True,
        "data": {
            "newApiAdminBaseUrl": cfg.admin_base_url,
            "embeddingModel": saved,
            "result": item,
        },
    }


@router.post("/custom/newapi/media-models")
async def save_custom_newapi_media_models(body: SaveMediaModelsBody) -> dict[str, Any]:
    try:
        require_ce_edition_management()
        specs, normalized_models = _build_media_model_channel_specs(
            body.models,
            allow_empty=bool(body.replace_catalog),
        )
        admin_ctx = _try_newapi_admin_config(body.new_api_base_url, body.database)
    except PermissionError as exc:
        raise _permission_error(exc) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    if admin_ctx is None:
        set_direct_multi_channel_mode(True)
        save_newapi_media_model_mappings(
            normalized_models,
            replace_catalog=body.replace_catalog,
        )
        _refresh_runtime_after_gateway_write()
        return {
            "ok": True,
            "data": {
                "directMode": True,
                "total": len(normalized_models),
                "succeeded": len(normalized_models),
                "failed": 0,
                "models": normalized_models,
                "results": [],
            },
        }

    cfg, admin = admin_ctx
    results: list[dict[str, Any]] = []
    for index, channel in enumerate(specs):
        try:
            payload = _build_channel_payload_from_spec(channel)
            result = upsert_channel(cfg, admin, payload)
            item: dict[str, Any] = {
                "index": index,
                "provider": channel.provider,
                "ok": result["ok"],
                "httpStatus": result["httpStatus"],
                "newApiResponse": result["newApiResponse"],
                "action": result.get("action"),
                "channelId": result.get("channelId"),
                "sentPayload": _mask_sent_channel_payload(
                    result.get("sentPayload") or payload
                ),
            }
            if not result["ok"]:
                response = result.get("newApiResponse")
                message = ""
                if isinstance(response, dict):
                    message = str(
                        response.get("message") or response.get("error") or ""
                    ).strip()
                item["error"] = message or "NewAPI rejected media model channel update"
            results.append(item)
        except Exception as exc:
            results.append(
                {
                    "index": index,
                    "provider": channel.provider,
                    "ok": False,
                    "error": str(exc),
                }
            )

    succeeded = sum(1 for item in results if item["ok"])
    failed = len(results) - succeeded
    if failed == 0:
        save_newapi_media_model_mappings(
            normalized_models,
            replace_catalog=body.replace_catalog,
        )

    return {
        "ok": failed == 0,
        "data": {
            "newApiAdminBaseUrl": cfg.admin_base_url,
            "total": len(results),
            "succeeded": succeeded,
            "failed": failed,
            "models": normalized_models if failed == 0 else {},
            "results": results,
        },
    }
