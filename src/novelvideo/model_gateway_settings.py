"""Runtime model gateway settings.

CE persists the selected official or bundled-NewAPI gateway in local settings,
which are its sole runtime credential source. EE has a control-plane DSN and
keeps its deployment environment as the sole credential source.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import os
import re
import sqlite3
import time
import tempfile
import threading
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from novelvideo.i18n_message import lmsg, message_text
from novelvideo.media_model_request_schema import MEDIA_MODEL_CATALOG_TYPES
from novelvideo.official_defaults import (
    DEFAULT_COGNEE_EMBEDDING_DIM,
    DEFAULT_COGNEE_EMBEDDING_MODEL,
    DEFAULT_COGNEE_EMBEDDING_PROVIDER,
    DEFAULT_EMBEDDING_BATCH_SIZE,
)
from novelvideo.official_media_catalog_schema import (
    catalog_version as _catalog_version,
    validate_official_media_catalog as _validate_official_media_catalog,
)
from novelvideo.shared.http_client import (
    PROXY_MODE_INHERIT,
    build_httpx_client,
    channel_proxy_mode,
    format_transport_error,
    normalize_channel_settings_proxy_mode,
    normalize_proxy_mode,
)
from novelvideo.shared.runtime_env import uses_local_ce_runtime
from novelvideo.sqlite_pragmas import configure_sqlite_connection

# 媒体模型映射可声明的类型：目录类型（图片/视频/白模）加上只做名称映射的音频。
_MEDIA_MAPPING_TYPES = frozenset(MEDIA_MODEL_CATALOG_TYPES)

MODE_OFFICIAL = "official"
MODE_CUSTOM = "custom"
MODE_HYBRID = "hybrid"
VALID_MODES = {MODE_OFFICIAL, MODE_CUSTOM, MODE_HYBRID}
# The operator-run RelayClaw relay endpoint. Only this host serves the
# "brainclaw" model: a third-party gateway pointed at the Official channel
# must use a model that exists on that gateway instead (see
# ``official_text_model`` and ``get_effective_llm_config``).
OFFICIAL_RELAY_BASE_URL = "https://relayclaw.cdnfg.com/v1"
CUSTOM_LLM_MODE_RELAYCLAW_BRAINCLAW = "relayclaw_brainclaw"
CUSTOM_LLM_MODE_ADVANCED = "advanced"
VALID_CUSTOM_LLM_MODES = {
    CUSTOM_LLM_MODE_RELAYCLAW_BRAINCLAW,
    CUSTOM_LLM_MODE_ADVANCED,
}
AGENT_LLM_MODE_INHERIT = "inherit"
AGENT_LLM_MODE_THIRD_PARTY = "third_party"
VALID_AGENT_LLM_MODES = {AGENT_LLM_MODE_INHERIT, AGENT_LLM_MODE_THIRD_PARTY}
REASONING_EFFORT_HIGH = "high"
REASONING_EFFORT_MEDIUM = "medium"
REASONING_EFFORT_LOW = "low"
REASONING_EFFORT_MINIMAL = "minimal"
REASONING_EFFORT_OFF = "off"
REASONING_EFFORT_INHERIT = "inherit"
DEFAULT_LLM_REASONING_EFFORT = REASONING_EFFORT_HIGH
VALID_LLM_REASONING_EFFORTS = (
    REASONING_EFFORT_HIGH,
    REASONING_EFFORT_MEDIUM,
    REASONING_EFFORT_LOW,
    REASONING_EFFORT_MINIMAL,
    REASONING_EFFORT_OFF,
)
VALID_LLM_REASONING_EFFORT_SET = frozenset(VALID_LLM_REASONING_EFFORTS)
LLM_REASONING_EFFORT_KEY = "llm_reasoning_effort"
LLM_FEATURE_REASONING_EFFORTS_KEY = "llm_feature_reasoning_efforts"
PLACEHOLDER_API_KEYS = {
    "your_newapi_token",
    "your_model_api_key",
    "your_api_key",
    "your_dc_key",
}
OFFICIAL_MEDIA_CATALOG_AUTO_UPDATE_KEY = "official_media_catalog_auto_update"
OFFICIAL_MEDIA_CATALOG_LAST_CHECKED_KEY = "official_media_catalog_last_checked_at"
OFFICIAL_MEDIA_CATALOG_REMOTE_URL_KEY = "official_media_catalog_remote_url"
OFFICIAL_MEDIA_CATALOG_ETAG_KEY = "official_media_catalog_etag"
OFFICIAL_MEDIA_CATALOG_REVISION_KEY = "official_media_catalog_revision"
OFFICIAL_MEDIA_CATALOG_PUBLISHED_AT_KEY = "official_media_catalog_published_at"
OFFICIAL_MEDIA_CATALOG_SHA256_KEY = "official_media_catalog_sha256"
OFFICIAL_MEDIA_CATALOG_LAST_ERROR_KEY = "official_media_catalog_last_error"
_OFFICIAL_MEDIA_CATALOG_WRITE_LOCK = threading.Lock()
CUSTOM_GATEWAY_DIRECT_MODE_KEY = "custom_gateway_direct_mode"
CUSTOM_FEATURE_MODEL_MAPPINGS_KEY = "custom_newapi_feature_model_mappings"
CUSTOM_MEDIA_MODELS_REPLACE_CATALOG_KEY = "custom_newapi_media_models_replace_catalog"
CUSTOM_IMAGE_SIZE_DIALECTS_KEY = "custom_newapi_image_size_dialects"
_VALID_IMAGE_SIZE_DIALECTS = frozenset({"dimensions", "aspect_ratio", "resolution"})
_MAX_LEARNED_IMAGE_SIZE_DIALECTS = 256

FEATURE_ENV_TO_ID: dict[str, str] = {
    "HERMES": "HERMES",
    "HERMES_MODEL": "HERMES",
    "CODEX_MODEL": "HERMES",
    "SEEDANCE2_PROMPT_COMPOSER": "SEEDANCE2_PROMPT_COMPOSER",
    "SEEDANCE2_PROMPT_COMPOSER_MODEL": "SEEDANCE2_PROMPT_COMPOSER",
    "IDENTITY_PLANNER_CAST": "IDENTITY_PLANNER_CAST",
    "IDENTITY_PLANNER_CAST_MODEL": "IDENTITY_PLANNER_CAST",
    "IDENTITY_PLANNER_ANALYSIS": "IDENTITY_PLANNER_ANALYSIS",
    "IDENTITY_PLANNER_ANALYSIS_MODEL": "IDENTITY_PLANNER_ANALYSIS",
    "IDENTITY_PLANNER_APPEARANCE": "IDENTITY_PLANNER_APPEARANCE",
    "IDENTITY_PLANNER_APPEARANCE_MODEL": "IDENTITY_PLANNER_APPEARANCE",
    "LITERAL_BEAT_META": "LITERAL_BEAT_META",
    "LITERAL_BEAT_META_MODEL": "LITERAL_BEAT_META",
    "SCENE_BUILD": "SCENE_BUILD",
    "SCENE_BUILD_MODEL": "SCENE_BUILD",
    "OVERLAP_MODEL": "SCENE_BUILD",
    "SPATIAL_MODEL": "SCENE_BUILD",
    "SCENE_OVERLAP_ANALYSIS_MODEL": "SCENE_BUILD",
    "SCENE_SPATIAL_CONTRACT_MODEL": "SCENE_BUILD",
    "CHARACTER_BUILD": "CHARACTER_BUILD",
    "CHARACTER_BUILD_MODEL": "CHARACTER_BUILD",
    "EPISODE_SCENE_PLANNER": "EPISODE_SCENE_PLANNER",
    "EPISODE_SCENE_PLANNER_MODEL": "EPISODE_SCENE_PLANNER",
    "EPISODE_PROP_PLANNER": "EPISODE_PROP_PLANNER",
    "EPISODE_PROP_PLANNER_MODEL": "EPISODE_PROP_PLANNER",
    "FREEZONE_TRANSLATION": "FREEZONE_TRANSLATION",
    "FREEZONE_TRANSLATION_MODEL": "FREEZONE_TRANSLATION",
    "FREEZONE_TEXT_WRITER": "FREEZONE_TEXT_WRITER",
    "FREEZONE_TEXT_WRITER_MODEL": "FREEZONE_TEXT_WRITER",
    "FREEZONE_STORY_SCRIPT": "FREEZONE_STORY_SCRIPT",
    "FREEZONE_STORY_SCRIPT_MODEL": "FREEZONE_STORY_SCRIPT",
    "FREEZONE_VIDEO_STORY_SCRIPT_MODEL": "FREEZONE_STORY_SCRIPT",
    "FREEZONE_RECIPE_COMPILER": "FREEZONE_RECIPE_COMPILER",
    "FREEZONE_RECIPE_COMPILER_MODEL": "FREEZONE_RECIPE_COMPILER",
    "FREEZONE_VISION": "FREEZONE_VISION",
    "FREEZONE_VISION_MODEL": "FREEZONE_VISION",
    "VOXEL_VLM_MODEL": "SCENE_BUILD",
    "STYLE_ANALYZER": "STYLE_ANALYZER",
    "STYLE_ANALYZER_MODEL": "STYLE_ANALYZER",
    "CONTENT_REWRITER": "CONTENT_REWRITER",
    "CONTENT_REWRITER_MODEL": "CONTENT_REWRITER",
    "SCREENPLAY_NORMALIZER": "SCREENPLAY_NORMALIZER",
    "SCREENPLAY_NORMALIZER_MODEL": "SCREENPLAY_NORMALIZER",
    "EPISODE_SCENE_RECONCILE": "EPISODE_SCENE_RECONCILE",
    "EPISODE_SCENE_RECONCILE_MODEL": "EPISODE_SCENE_RECONCILE",
    "NARRATED_SCENE_ASSET": "NARRATED_SCENE_ASSET",
    "NARRATED_SCENE_ASSET_MODEL": "NARRATED_SCENE_ASSET",
    "STAGING_PROP": "STAGING_PROP",
    "STAGING_PROP_MODEL": "STAGING_PROP",
    "PREVIZ_BLOCKOUT": "PREVIZ_BLOCKOUT",
    "PREVIZ_BLOCKOUT_MODEL": "PREVIZ_BLOCKOUT",
    "COGNEE": "COGNEE",
    "COGNEE_LLM_MODEL": "COGNEE",
}

_DC_DEFAULT_MODEL_TO_FEATURE_ID: dict[str, str] = {
    "hermes": "HERMES",
    "dc-hermes-llm": "HERMES",
    "dc-codex-agent-llm": "HERMES",
    "dc-seedance2-prompt-composer-llm": "SEEDANCE2_PROMPT_COMPOSER",
    "dc-identity-cast-planner-llm": "IDENTITY_PLANNER_CAST",
    "dc-identity-analysis-planner-llm": "IDENTITY_PLANNER_ANALYSIS",
    "dc-identity-appearance-writer-llm": "IDENTITY_PLANNER_APPEARANCE",
    "dc-literal-beat-meta-llm": "LITERAL_BEAT_META",
    "dc-scene-builder-llm": "SCENE_BUILD",
    "dc-scene-overlap-analyzer-llm": "SCENE_BUILD",
    "dc-scene-spatial-contract-llm": "SCENE_BUILD",
    "dc-character-builder-llm": "CHARACTER_BUILD",
    "dc-episode-scene-planner-llm": "EPISODE_SCENE_PLANNER",
    "dc-episode-prop-planner-llm": "EPISODE_PROP_PLANNER",
    "dc-freezone-translator-llm": "FREEZONE_TRANSLATION",
    "dc-freezone-text-writer-llm": "FREEZONE_TEXT_WRITER",
    "dc-freezone-story-script-writer-llm": "FREEZONE_STORY_SCRIPT",
    "dc-freezone-recipe-compiler-llm": "FREEZONE_RECIPE_COMPILER",
    "dc-freezone-vision-llm": "FREEZONE_VISION",
    "dc-style-analyzer-llm": "STYLE_ANALYZER",
    "dc-content-rewriter-llm": "CONTENT_REWRITER",
    "dc-screenplay-normalizer-llm": "SCREENPLAY_NORMALIZER",
    "dc-episode-scene-reconciler-llm": "EPISODE_SCENE_RECONCILE",
    "dc-narrated-scene-asset-planner-llm": "NARRATED_SCENE_ASSET",
    "dc-staging-prop-planner-llm": "STAGING_PROP",
    "dc-previz-blockout-llm": "PREVIZ_BLOCKOUT",
    "dc-cognee-llm": "COGNEE",
}


def normalize_feature_id(feature_key: str | None) -> str:
    clean = str(feature_key or "").strip()
    if not clean:
        return ""
    lowered = clean.lower()
    if lowered in _DC_DEFAULT_MODEL_TO_FEATURE_ID:
        return _DC_DEFAULT_MODEL_TO_FEATURE_ID[lowered]
    upper = clean.upper()
    return FEATURE_ENV_TO_ID.get(upper, upper)


def _decode_feature_model_mappings(raw: str | None) -> dict[str, dict[str, str]]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    if not isinstance(parsed, dict):
        return {}
    result: dict[str, dict[str, str]] = {}
    for feature_key, item in parsed.items():
        canonical = normalize_feature_id(str(feature_key or ""))
        if not canonical or not isinstance(item, dict):
            continue
        provider = str(item.get("provider") or "").strip().lower()
        upstream_model = str(item.get("upstreamModel") or "").strip()
        channel_id = str(item.get("channelId") or "").strip().lower()
        if not provider and not channel_id:
            continue
        entry: dict[str, str] = {
            "provider": provider,
            "upstreamModel": upstream_model,
        }
        if channel_id:
            entry["channelId"] = channel_id
        result[canonical] = entry
    return result


@dataclass(frozen=True)
class EffectiveNewApiConfig:
    mode: str
    source: str
    base_url: str
    api_key: str


@dataclass(frozen=True)
class EffectiveLlmConfig:
    mode: str
    source: str
    base_url: str
    api_key: str
    model: str
    is_brainclaw: bool
    provider: str = ""
    channel_id: str = ""
    proxy_mode: str = PROXY_MODE_INHERIT


@dataclass(frozen=True)
class DirectMediaGatewayTarget:
    model: str
    upstream_model: str
    base_url: str
    api_key: str = field(repr=False)
    provider: str = ""
    channel_id: str = ""
    mapping: dict[str, Any] = field(default_factory=dict)
    proxy_mode: str = PROXY_MODE_INHERIT


@dataclass(frozen=True)
class EffectiveMediaRelayConfig:
    source: str
    provider: str
    ttl_seconds: int
    endpoint: str
    bucket: str
    access_key_id: str = field(repr=False)
    access_key_secret: str = field(repr=False)
    cloud_name: str = ""
    cloudinary_api_key: str = field(default="", repr=False)
    cloudinary_api_secret: str = field(default="", repr=False)
    cloudinary_folder: str = ""
    s3_endpoint: str = ""
    s3_bucket: str = ""
    s3_access_key_id: str = field(default="", repr=False)
    s3_access_key_secret: str = field(default="", repr=False)
    s3_region: str = "us-east-1"
    s3_path_style: bool = False


@dataclass(frozen=True)
class EffectiveCogneeEmbeddingConfig:
    source: str
    provider: str
    model: str
    dimensions: str
    upstream_provider: str
    upstream_model: str
    batch_size: str = ""
    base_url: str = ""
    api_key: str = field(default="", repr=False)
    channel_id: str = ""


def mask_secret(value: str) -> str:
    clean = str(value or "").strip()
    if not clean:
        return ""
    if len(clean) <= 10:
        return "*" * len(clean)
    return f"{clean[:4]}...{clean[-4:]}"


def normalize_api_key(value: str | None) -> str:
    clean = str(value or "").strip()
    if not clean:
        return ""
    lowered = clean.lower()
    if lowered in PLACEHOLDER_API_KEYS:
        return ""
    if lowered.startswith("your_") or lowered.startswith("<your_"):
        return ""
    return clean


def normalize_gateway_mode(value: str | None) -> str:
    mode = str(value or "").strip().lower()
    # No gateway is configured by default: a fresh install starts in Custom
    # mode with no base URL and no key, so the status reports
    # ``effective.configured == False`` instead of pointing at a relay the
    # operator never chose.
    return mode if mode in VALID_MODES else MODE_CUSTOM


def normalize_custom_llm_mode(value: str | None) -> str:
    mode = str(value or "").strip().lower()
    return mode if mode in VALID_CUSTOM_LLM_MODES else CUSTOM_LLM_MODE_ADVANCED


def normalize_agent_llm_mode(value: str | None) -> str:
    mode = str(value or "").strip().lower()
    return mode if mode in VALID_AGENT_LLM_MODES else AGENT_LLM_MODE_INHERIT


def normalize_relay_base_url(value: str | None) -> str:
    base = str(value or "").strip().rstrip("/")
    if not base:
        return ""
    if base.endswith("/v1"):
        return base
    return f"{base}/v1"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _settings_db_path() -> Path:
    from novelvideo import config

    return Path(config.STATE_DIR) / "local" / "settings.db"


def _connect() -> sqlite3.Connection:
    path = _settings_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    for attempt in range(3):
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(str(path), timeout=10, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            configure_sqlite_connection(conn)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS runtime_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """)
            conn.commit()
            return conn
        except sqlite3.OperationalError as exc:
            if conn is not None:
                conn.close()
            retryable = any(
                marker in str(exc).lower()
                for marker in (
                    "disk i/o error",
                    "database is locked",
                    "database is busy",
                )
            )
            if not retryable or attempt == 2:
                raise
            time.sleep(0.05 * (attempt + 1))
        except Exception:
            if conn is not None:
                conn.close()
            raise
    raise RuntimeError("failed to open model gateway settings database")


def _read_all() -> dict[str, str]:
    conn = _connect()
    try:
        rows = conn.execute("SELECT key, value FROM runtime_settings").fetchall()
        return {str(row["key"]): str(row["value"]) for row in rows}
    finally:
        conn.close()


def _uses_ce_gateway_settings() -> bool:
    """Return whether this process owns the CE-local gateway settings database."""
    return uses_local_ce_runtime()


def _write_many(values: dict[str, str]) -> None:
    now = _now_iso()
    conn = _connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        for key, value in values.items():
            conn.execute(
                """
                INSERT INTO runtime_settings(key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (key, str(value or ""), now),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def set_model_gateway_mode(mode: str) -> None:
    _write_many({"model_gateway_mode": normalize_gateway_mode(mode)})


def set_custom_llm_mode(mode: str) -> None:
    """Choose how Custom mode routes LLM traffic.

    This is a setting *inside* Custom mode: it only matters while
    ``model_gateway_mode`` is ``custom``, and choosing it never activates
    Custom mode. Official and Hybrid always use BrainClaw and ignore it.
    """
    _write_many({"custom_llm_mode": normalize_custom_llm_mode(mode)})


def save_relayclaw_brainclaw_key(
    *,
    api_key: str = "",
    base_url: str = "",
) -> None:
    """Persist the BrainClaw LLM endpoint and select BrainClaw for Custom mode.

    Like :func:`set_custom_llm_mode`, this does not change the active gateway
    mode; activating Custom stays with the explicit enable action.
    """
    values = {"custom_llm_mode": CUSTOM_LLM_MODE_RELAYCLAW_BRAINCLAW}
    clean_api_key = str(api_key or "").strip()
    clean_base_url = normalize_relay_base_url(base_url)
    if clean_api_key:
        values["brainclaw_newapi_api_key"] = clean_api_key
    if clean_base_url:
        values["brainclaw_newapi_base_url"] = clean_base_url
    _write_many(values)


def save_agent_llm_config(
    *, mode: str, base_url: str = "", api_key: str = "", model: str = ""
) -> None:
    """Persist an Agent-only LLM route without changing media gateway mode."""
    normalized_mode = normalize_agent_llm_mode(mode)
    values = {"agent_llm_mode": normalized_mode}
    if normalized_mode == AGENT_LLM_MODE_THIRD_PARTY:
        clean_base_url = normalize_relay_base_url(base_url)
        clean_api_key = normalize_api_key(api_key)
        clean_model = str(model or "").strip()
        if clean_base_url:
            values["agent_llm_base_url"] = clean_base_url
        if clean_api_key:
            values["agent_llm_api_key"] = clean_api_key
        if clean_model:
            values["agent_llm_model"] = clean_model
    _write_many(values)


def save_official_newapi_key(
    *,
    api_key: str,
    base_url: str = "",
    activate: bool = True,
) -> None:
    """Persist the bring-your-own official relay key and base URL.

    The official gateway has no pre-filled URL: ``base_url`` is the relay
    the operator configured themselves (stored as
    ``official_newapi_base_url``). When ``base_url`` is empty an existing
    stored URL is left untouched.
    """
    values = {
        "official_newapi_api_key": str(api_key or "").strip(),
    }
    clean_base_url = normalize_relay_base_url(base_url)
    if clean_base_url:
        values["official_newapi_base_url"] = clean_base_url
    if activate:
        values["model_gateway_mode"] = MODE_OFFICIAL
    _write_many(values)


def save_official_text_model(model: str) -> None:
    """Persist the text model for an Official channel on a third-party relay.

    The model is resolved (and validated) by ``test_official_gateway`` at
    save time, so text routes never have to probe the gateway's model list
    on every call. An empty value clears the stored model.
    """
    _write_many({"official_text_model": str(model or "").strip()})


def normalize_feature_reasoning_key(feature_key: str | None) -> str:
    """Normalize a feature identifier or env var name (stripping trailing ``_MODEL``)."""
    raw = str(feature_key or "").strip().upper()
    if raw.endswith("_MODEL"):
        raw = raw[:-6]
    return raw


def normalize_reasoning_effort(
    value: str | None,
    *,
    default: str = DEFAULT_LLM_REASONING_EFFORT,
) -> str:
    """Normalize a stored or env reasoning effort value, falling back to ``default``."""
    raw = str(value or "").strip().lower()
    if raw in VALID_LLM_REASONING_EFFORT_SET:
        return raw
    return default


def validate_reasoning_effort(
    value: str | None,
    *,
    allow_inherit: bool = False,
) -> str:
    """Validate an explicit reasoning effort choice from API/UI input."""
    raw = str(value or "").strip().lower()
    if allow_inherit and raw in {"", REASONING_EFFORT_INHERIT}:
        return REASONING_EFFORT_INHERIT
    if raw in VALID_LLM_REASONING_EFFORT_SET:
        return raw
    supported = ", ".join(VALID_LLM_REASONING_EFFORTS)
    raise ValueError(f"unsupported reasoning effort {value!r}; expected one of: {supported}")


def _decode_feature_reasoning_efforts(value: str | None) -> dict[str, str]:
    if not value:
        return {}
    try:
        raw = json.loads(value)
    except json.JSONDecodeError:
        return {}
    if not isinstance(raw, dict):
        return {}
    efforts: dict[str, str] = {}
    for key, item in raw.items():
        feature = normalize_feature_reasoning_key(str(key or ""))
        if not feature or feature == "MODEL_NAME":
            continue
        clean = str(item or "").strip().lower()
        if clean in VALID_LLM_REASONING_EFFORT_SET:
            efforts[feature] = clean
    return efforts


def _env_reasoning_effort() -> str:
    return normalize_reasoning_effort(
        os.environ.get("LLM_REASONING_EFFORT"),
        default=DEFAULT_LLM_REASONING_EFFORT,
    )


def get_llm_reasoning_settings() -> dict[str, Any]:
    """Return the persisted default and per-feature LLM thinking level settings."""
    env_default = _env_reasoning_effort()
    if not _uses_ce_gateway_settings():
        return {"defaultEffort": env_default, "featureEfforts": {}}
    settings = _read_all()
    default_effort = normalize_reasoning_effort(
        settings.get(LLM_REASONING_EFFORT_KEY),
        default=env_default,
    )
    feature_efforts = _decode_feature_reasoning_efforts(
        settings.get(LLM_FEATURE_REASONING_EFFORTS_KEY)
    )
    return {
        "defaultEffort": default_effort,
        "featureEfforts": feature_efforts,
    }


def save_llm_reasoning_settings(
    *,
    default_effort: str | None = None,
    feature_efforts: dict[str, str | None] | None = None,
    replace_features: bool = False,
) -> dict[str, Any]:
    """Persist default and/or per-feature LLM thinking levels in CE settings.db."""
    values: dict[str, str] = {}
    if default_effort is not None:
        values[LLM_REASONING_EFFORT_KEY] = validate_reasoning_effort(default_effort)

    if feature_efforts is not None:
        current = get_llm_reasoning_settings()["featureEfforts"]
        next_features: dict[str, str] = {} if replace_features else dict(current)
        for key, item in feature_efforts.items():
            feature = normalize_feature_reasoning_key(key)
            if not feature or feature == "MODEL_NAME":
                continue
            validated = validate_reasoning_effort(item, allow_inherit=True)
            if validated == REASONING_EFFORT_INHERIT:
                next_features.pop(feature, None)
            else:
                next_features[feature] = validated
        values[LLM_FEATURE_REASONING_EFFORTS_KEY] = json.dumps(
            next_features, ensure_ascii=False, separators=(",", ":")
        )

    if values:
        _write_many(values)
    return get_llm_reasoning_settings()


def get_feature_reasoning_effort_override(feature_key: str | None) -> str | None:
    """Return an explicit per-feature thinking level override (including ``'off'``), or None."""
    feature = normalize_feature_reasoning_key(feature_key)
    if not feature or feature == "MODEL_NAME":
        return None
    settings = get_llm_reasoning_settings()
    return settings["featureEfforts"].get(feature)


def get_explicit_llm_reasoning_effort(feature_key: str | None = None) -> str | None:
    """Return a saved CE override (per-feature or saved global) without falling back to the high default.

    Returns ``None`` when no explicit thinking-level preference has been saved,
    letting callers with dedicated defaults (such as env-configured Codex or Recipe
    compiler) keep their existing behavior until the user sets one.
    """
    if not _uses_ce_gateway_settings():
        return None
    settings = _read_all()
    feature = normalize_feature_reasoning_key(feature_key)
    if feature and feature != "MODEL_NAME":
        feature_efforts = _decode_feature_reasoning_efforts(
            settings.get(LLM_FEATURE_REASONING_EFFORTS_KEY)
        )
        if feature in feature_efforts:
            return feature_efforts[feature]
    raw_default = str(settings.get(LLM_REASONING_EFFORT_KEY) or "").strip().lower()
    if raw_default in VALID_LLM_REASONING_EFFORT_SET:
        return raw_default
    return None


def get_effective_reasoning_effort(feature_key: str | None = None) -> str | None:
    """Resolve the active OpenAI ``reasoning_effort`` value, or ``None`` when turned off."""
    override = get_feature_reasoning_effort_override(feature_key)
    selected = (
        override
        if override is not None
        else get_llm_reasoning_settings()["defaultEffort"]
    )
    if selected == REASONING_EFFORT_OFF:
        return None
    return selected


def save_custom_newapi_gateway(
    *,
    base_url: str,
    api_key: str,
    admin_base_url: str = "",
    token_name: str = "",
    token_id: int | str = "",
    activate: bool = True,
) -> None:
    normalized_base = normalize_relay_base_url(base_url)
    clean_admin = str(admin_base_url or "").strip().rstrip("/")
    values = {
        "custom_newapi_base_url": normalized_base,
        "custom_newapi_api_key": str(api_key or "").strip(),
        "custom_newapi_admin_base_url": clean_admin,
        "custom_newapi_token_name": str(token_name or "").strip(),
        "custom_newapi_token_id": str(token_id or "").strip(),
    }
    if normalized_base or clean_admin:
        values[CUSTOM_GATEWAY_DIRECT_MODE_KEY] = "0"
    if activate:
        values["model_gateway_mode"] = MODE_CUSTOM
    _write_many(values)


def save_newapi_database_config(
    *,
    sql_dsn: str,
    sqlite_path: str = "",
    admin_username: str = "",
) -> None:
    _write_many(
        {
            "custom_newapi_db_sql_dsn": str(sql_dsn or "").strip(),
            "custom_newapi_db_sqlite_path": str(sqlite_path or "").strip(),
            "custom_newapi_admin_username": str(admin_username or "").strip(),
        }
    )


_PROVIDER_CHANNEL_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")


def _normalize_provider_channel_id(value: Any, provider: str) -> str:
    """Return a stored channel id, migrating legacy entries to ``provider``.

    Entries saved before channel ids existed carry no ``id``; they migrate
    to ``id == provider`` so a single pre-existing channel keeps its
    identity (and its plain ``DC-{provider}`` NewAPI channel name).
    """
    raw = str(value or "").strip().lower()
    if raw and _PROVIDER_CHANNEL_ID_RE.match(raw):
        return raw
    return provider


def _decode_provider_channels(value: str | None) -> list[dict[str, Any]]:
    if not value:
        return []
    try:
        raw = json.loads(value)
    except json.JSONDecodeError:
        return []
    if not isinstance(raw, list):
        return []

    channels: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        provider = str(item.get("provider") or "").strip().lower()
        if not provider:
            continue
        # A provider may now have several configurations; dedupe by channel
        # id, not by provider.
        channel_id = _normalize_provider_channel_id(item.get("id"), provider)
        if channel_id in seen:
            continue
        seen.add(channel_id)
        name = str(item.get("name") or "").strip()[:64]
        channels.append(
            {
                "id": channel_id,
                "provider": provider,
                **({"name": name} if name else {}),
                "type": max(0, int(item.get("type") or 0)),
                "upstreamKey": str(item.get("upstreamKey") or "").strip(),
                "baseUrl": str(item.get("baseUrl") or "").strip().rstrip("/"),
                "priority": int(item.get("priority") or 0),
                "settings": normalize_channel_settings_proxy_mode(
                    item.get("settings")
                    if isinstance(item.get("settings"), dict)
                    else {}
                ),
            }
        )
    return channels


def _decode_media_model_mappings(value: str | None) -> dict[str, dict[str, Any]]:
    if not value:
        return {}
    try:
        raw = json.loads(value)
    except json.JSONDecodeError:
        return {}
    if not isinstance(raw, dict):
        return {}

    mappings: dict[str, dict[str, Any]] = {}
    for model, item in raw.items():
        model_name = str(model or "").strip()
        if not model_name or not isinstance(item, dict):
            continue
        provider = str(item.get("provider") or "").strip().lower()
        if not provider:
            continue
        media_type = str(item.get("mediaType") or "").strip().lower()
        config = item.get("config") if isinstance(item.get("config"), dict) else {}
        mapping: dict[str, Any] = {
            "provider": provider,
            "upstreamModel": str(item.get("upstreamModel") or "").strip(),
        }
        channel_id = str(item.get("channelId") or "").strip().lower()
        if channel_id:
            # Which provider-channel instance serves this model. Absent for
            # legacy mappings, which resolve by provider (first instance).
            mapping["channelId"] = channel_id
        if media_type in _MEDIA_MAPPING_TYPES:
            mapping["mediaType"] = media_type
        if str(item.get("label") or "").strip():
            mapping["label"] = str(item.get("label") or "").strip()
        if "enabled" in item:
            mapping["enabled"] = item.get("enabled") is not False
        if "sortOrder" in item:
            mapping["sortOrder"] = int(item.get("sortOrder") or 100)
        if config:
            mapping["config"] = config
        mappings[model_name] = mapping
    return mappings


def _decode_embedding_model_config(value: str | None) -> dict[str, Any]:
    if not value:
        return {}
    try:
        raw = json.loads(value)
    except json.JSONDecodeError:
        return {}
    if not isinstance(raw, dict):
        return {}

    provider = str(raw.get("provider") or "").strip().lower()
    upstream_model = str(raw.get("upstreamModel") or "").strip()
    dimensions = _int_setting(
        str(raw.get("dimension") or raw.get("dimensions") or ""), 0
    )
    batch_size = _int_setting(
        str(raw.get("batchSize") or raw.get("batch_size") or ""), 0
    )
    if not provider or not upstream_model or dimensions <= 0:
        return {}
    result: dict[str, Any] = {
        "provider": provider,
        "upstreamModel": upstream_model,
        "dimension": dimensions,
        # Retain the field for API compatibility, but request behavior is an
        # internal model contract and cannot be disabled by saved CE settings.
        "sendDimensions": True,
        "internalModel": "DC-cognee-embedding",
    }
    channel_id = str(raw.get("channelId") or "").strip().lower()
    if channel_id:
        result["channelId"] = channel_id
    if batch_size > 0:
        result["batchSize"] = batch_size
    return result


def get_newapi_provider_channels() -> list[dict[str, Any]]:
    settings = get_model_gateway_settings()
    return _decode_provider_channels(settings.get("custom_newapi_provider_channels"))


def get_newapi_provider_channel(provider: str) -> dict[str, Any] | None:
    wanted = str(provider or "").strip().lower()
    if not wanted:
        return None
    for channel in get_newapi_provider_channels():
        if channel["provider"] == wanted:
            return channel
    return None


def get_newapi_provider_channel_by_id(channel_id: str) -> dict[str, Any] | None:
    wanted = str(channel_id or "").strip().lower()
    if not wanted:
        return None
    for channel in get_newapi_provider_channels():
        if channel["id"] == wanted:
            return channel
    return None


def _new_provider_channel_id(provider: str) -> str:
    """Generate a fresh channel id for a second (or later) provider instance."""
    return f"{provider}-{uuid.uuid4().hex[:8]}"


def parse_comfyui_channel_workflows(
    settings: dict[str, Any],
) -> tuple[list[str], list[str]]:
    comfyui = settings.get("comfyui")
    if not isinstance(comfyui, dict):
        raise ValueError("ComfyUI settings are required")
    routes = comfyui.get("workflow_routes")
    if routes is not None:
        if not isinstance(routes, list) or not routes:
            raise ValueError("ComfyUI requires at least one workflow route")
        route_ids: list[str] = []
        configured_model = str(comfyui.get("model_name") or "").strip()
        models: set[str] = {configured_model} if configured_model else set()
        for route in routes:
            if not isinstance(route, dict):
                raise ValueError("each ComfyUI workflow route must be an object")
            route_id = str(route.get("id") or "").strip()
            workflow = route.get("workflow")
            match = route.get("match")
            route_models = match.get("models") if isinstance(match, dict) else None
            if not route_id or route_id in route_ids:
                raise ValueError("each ComfyUI workflow route requires a unique id")
            if route_models is not None:
                if (
                    not isinstance(route_models, list)
                    or len(route_models) != 1
                    or not str(route_models[0] or "").strip()
                ):
                    raise ValueError(
                        "each ComfyUI workflow route accepts at most one model name"
                    )
                models.add(str(route_models[0]).strip())
            if not isinstance(workflow, dict) or not workflow:
                raise ValueError(
                    "each ComfyUI workflow route requires an API Format JSON object"
                )
            if not any(
                isinstance(node, dict) and ("class_type" in node or "inputs" in node)
                for node in workflow.values()
            ):
                raise ValueError(
                    f"ComfyUI workflow {route_id} must use exported API Format"
                )
            route_ids.append(route_id)
        if len(models) != 1:
            raise ValueError("a ComfyUI channel supports one model name")
        return sorted(models), route_ids

    workflows = comfyui.get("workflow_by_model")
    if not isinstance(workflows, dict) or not workflows:
        raise ValueError("ComfyUI requires at least one model workflow")
    for model, workflow in workflows.items():
        if (
            not str(model or "").strip()
            or not isinstance(workflow, dict)
            or not workflow
        ):
            raise ValueError(
                "each ComfyUI workflow requires a model name and JSON object"
            )
        if not any(
            isinstance(node, dict) and ("class_type" in node or "inputs" in node)
            for node in workflow.values()
        ):
            raise ValueError(
                f"ComfyUI workflow for {model} must use exported API Format"
            )
    return (
        [str(model).strip() for model in workflows],
        [str(model) for model in workflows],
    )


def save_newapi_provider_channels(
    channels: list[dict[str, Any]],
    *,
    preserve_unmentioned: bool = False,
) -> list[dict[str, Any]]:
    current_settings = get_model_gateway_settings()
    existing_channels = _decode_provider_channels(
        current_settings.get("custom_newapi_provider_channels")
    )
    existing_by_id = {channel["id"]: channel for channel in existing_channels}
    existing_by_provider: dict[str, list[dict[str, Any]]] = {}
    for channel in existing_channels:
        existing_by_provider.setdefault(channel["provider"], []).append(channel)
    normalized: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in channels:
        if not isinstance(item, dict):
            continue
        provider = str(item.get("provider") or "").strip().lower()
        if not provider:
            continue
        raw_id = str(item.get("id") or "").strip().lower()
        if raw_id and _PROVIDER_CHANNEL_ID_RE.match(raw_id):
            channel_id = raw_id
        elif raw_id:
            # An unusable id is ignored rather than stored: the channel is
            # treated as a new instance of its provider.
            channel_id = ""
        else:
            channel_id = ""
        if channel_id and channel_id in seen:
            continue
        if not channel_id:
            # Re-saving the provider's only existing channel keeps its id
            # (legacy entries migrate to ``id == provider`` on decode, so
            # this also preserves them). A second instance gets a fresh id.
            sole_existing = existing_by_provider.get(provider, [])
            if len(sole_existing) == 1 and sole_existing[0]["id"] not in seen:
                channel_id = sole_existing[0]["id"]
            else:
                channel_id = _new_provider_channel_id(provider)
                while channel_id in seen or channel_id in existing_by_id:
                    channel_id = _new_provider_channel_id(provider)
        seen.add(channel_id)
        has_explicit_id = bool(str(item.get("id") or "").strip())
        previous = existing_by_id.get(channel_id, {})
        if (
            not previous
            and not has_explicit_id
            and len(existing_by_provider.get(provider, [])) == 1
        ):
            # Legacy caller saved by provider only: carry the stored key,
            # type, priority and settings forward. Explicitly identified
            # channels must never inherit another instance's key.
            previous = existing_by_provider[provider][0]
        clear_key = bool(item.get("clearKey"))
        upstream_key = (
            ""
            if clear_key
            else (
                str(item.get("upstreamKey") or "").strip()
                or previous.get("upstreamKey", "")
            )
        )
        raw_name = item.get("name")
        name = (
            str(raw_name or "").strip()[:64]
            if "name" in item
            else str(previous.get("name") or "").strip()[:64]
        )
        base_url = str(item.get("baseUrl") or "").strip().rstrip("/")
        channel_type = max(
            0,
            int(item.get("type") or previous.get("type") or 0),
        )
        if provider == "comfyui" and channel_type == 0:
            channel_type = 63
        raw_priority = item.get("priority")
        priority = int(
            previous.get("priority", 0) if raw_priority is None else raw_priority
        )
        raw_settings = item.get("settings", previous.get("settings", {}))
        channel_settings = normalize_channel_settings_proxy_mode(
            raw_settings if isinstance(raw_settings, dict) else {}
        )
        if provider == "comfyui":
            if not base_url:
                raise ValueError("baseUrl is required for provider comfyui")
            parse_comfyui_channel_workflows(channel_settings)
        if not upstream_key and provider != "comfyui":
            raise ValueError(f"upstreamKey is required for provider {provider}")
        normalized.append(
            {
                "id": channel_id,
                "provider": provider,
                **({"name": name} if name else {}),
                "type": channel_type,
                "upstreamKey": upstream_key,
                "baseUrl": base_url,
                "priority": priority,
                "settings": channel_settings,
            }
        )
    if preserve_unmentioned:
        normalized.extend(
            channel for channel in existing_channels if channel["id"] not in seen
        )
    values = {
        "custom_newapi_provider_channels": json.dumps(
            normalized,
            ensure_ascii=False,
            separators=(",", ":"),
        )
    }
    if not preserve_unmentioned:
        removed_ids = {channel["id"] for channel in existing_channels} - seen
        remaining_providers = {channel["provider"] for channel in normalized}
        removed_providers = set(existing_by_provider) - remaining_providers
        surviving_ids = {channel["id"] for channel in normalized}
        if removed_ids:
            media_mappings = _decode_media_model_mappings(
                current_settings.get("custom_newapi_media_model_mappings")
            )
            media_mappings = {
                model: mapping
                for model, mapping in media_mappings.items()
                # A mapping survives when its provider still has an
                # instance, or when it pins a channel id that still exists.
                # (A pin to an id removed in an earlier save is dangling,
                # so it must not keep the mapping alive.)
                if mapping.get("provider") not in removed_providers
                or mapping.get("channelId") in surviving_ids
            }
            values["custom_newapi_media_model_mappings"] = json.dumps(
                media_mappings,
                ensure_ascii=False,
                separators=(",", ":"),
            )
            embedding_model = _decode_embedding_model_config(
                current_settings.get("custom_newapi_embedding_model")
            )
            if embedding_model.get("provider") in removed_providers and (
                not embedding_model.get("channelId")
                or embedding_model.get("channelId") not in surviving_ids
            ):
                values["custom_newapi_embedding_model"] = "{}"
            feature_mappings = _decode_feature_model_mappings(
                current_settings.get(CUSTOM_FEATURE_MODEL_MAPPINGS_KEY)
            )
            if feature_mappings:
                pruned_feature_mappings = {
                    feature_id: mapping
                    for feature_id, mapping in feature_mappings.items()
                    if (
                        mapping.get("channelId")
                        and mapping.get("channelId") in surviving_ids
                    )
                    or (
                        (
                            not mapping.get("channelId")
                            or mapping.get("channelId") not in removed_ids
                        )
                        and mapping.get("provider") not in removed_providers
                    )
                }
                values[CUSTOM_FEATURE_MODEL_MAPPINGS_KEY] = json.dumps(
                    pruned_feature_mappings,
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
    _write_many(values)
    return normalized


def get_newapi_media_model_mappings() -> dict[str, dict[str, Any]]:
    if not _uses_ce_gateway_settings():
        return {}
    settings = get_model_gateway_settings()
    return _decode_media_model_mappings(
        settings.get("custom_newapi_media_model_mappings")
    )


def save_newapi_media_model_mappings(
    mappings: dict[str, dict[str, Any]],
    *,
    replace_catalog: bool | None = None,
) -> dict[str, dict[str, Any]]:
    from novelvideo.media_model_request_schema import (
        MEDIA_MODEL_CATALOG_TYPES,
        default_media_model_request,
        normalize_media_model_catalog_config,
        validate_media_model_catalog_config,
    )

    normalized: dict[str, dict[str, Any]] = {}
    for model, item in mappings.items():
        model_name = str(model or "").strip()
        if not model_name:
            continue
        provider = str(item.get("provider") or "").strip().lower()
        if not provider:
            raise ValueError(f"provider is required for media model {model_name}")
        media_type = str(item.get("mediaType") or "").strip().lower()
        config = item.get("config") if isinstance(item.get("config"), dict) else {}
        if media_type in MEDIA_MODEL_CATALOG_TYPES:
            config = normalize_media_model_catalog_config(config)
            if media_type == "audio":
                config.setdefault("request", default_media_model_request(media_type))
            validate_media_model_catalog_config(config, media_type)
        normalized_item: dict[str, Any] = {
            "provider": provider,
            "upstreamModel": str(item.get("upstreamModel") or "").strip(),
        }
        channel_id = str(item.get("channelId") or "").strip().lower()
        if channel_id:
            normalized_item["channelId"] = channel_id
        if media_type in _MEDIA_MAPPING_TYPES:
            normalized_item["mediaType"] = media_type
        label = str(item.get("label") or "").strip()
        if label:
            normalized_item["label"] = label
        if "enabled" in item:
            normalized_item["enabled"] = item.get("enabled") is not False
        if "sortOrder" in item:
            normalized_item["sortOrder"] = int(item.get("sortOrder") or 100)
        if config:
            normalized_item["config"] = config
        normalized[model_name] = normalized_item
    values = {
        "custom_newapi_media_model_mappings": json.dumps(
            normalized,
            ensure_ascii=False,
            separators=(",", ":"),
        )
    }
    if replace_catalog is not None:
        values[CUSTOM_MEDIA_MODELS_REPLACE_CATALOG_KEY] = "1" if replace_catalog else "0"
    _write_many(values)
    return normalized


def is_media_models_catalog_replaced() -> bool:
    if not _uses_ce_gateway_settings():
        return False
    settings = get_model_gateway_settings()
    return settings.get(CUSTOM_MEDIA_MODELS_REPLACE_CATALOG_KEY, "").strip() == "1"


def build_newapi_media_model_mappings_status() -> dict[str, dict[str, Any]]:
    return get_newapi_media_model_mappings()


def _official_media_catalog_bundle_path() -> Path:
    return Path(__file__).with_name("official_media_models.json")


def _official_media_catalog_cache_path() -> Path:
    from novelvideo import config

    return Path(config.STATE_DIR) / "local" / "official_media_models.json"


def _read_official_media_catalog(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError("official media model configuration is invalid") from exc
    try:
        return _validate_official_media_catalog(payload)
    except ValueError as exc:
        raise RuntimeError("official media model configuration is invalid") from exc


def _effective_official_media_catalog() -> tuple[dict[str, Any], str]:
    bundled = _read_official_media_catalog(_official_media_catalog_bundle_path())
    cache_path = _official_media_catalog_cache_path()
    if cache_path.is_file():
        try:
            cached = _read_official_media_catalog(cache_path)
            if _catalog_version(cached) >= _catalog_version(bundled):
                return cached, "remote"
        except RuntimeError:
            pass
    return bundled, "bundled"


def _official_media_catalog_digest(payload: dict[str, Any]) -> str:
    encoded = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def get_official_media_catalog_update_status() -> dict[str, Any]:
    settings = _read_all()
    payload, source = _effective_official_media_catalog()
    digest = _official_media_catalog_digest(payload)
    metadata_matches = settings.get(OFFICIAL_MEDIA_CATALOG_SHA256_KEY) == digest
    return {
        "autoUpdate": settings.get(OFFICIAL_MEDIA_CATALOG_AUTO_UPDATE_KEY, "0")
        != "0",
        "source": source,
        "schemaVersion": int(payload.get("version") or 1),
        "catalogVersion": str(
            payload.get("catalogVersion") or payload.get("version") or "1"
        ),
        "modelCount": len(payload["mediaModels"]),
        "lastCheckedAt": settings.get(OFFICIAL_MEDIA_CATALOG_LAST_CHECKED_KEY, ""),
        "sha256": digest,
        "revision": (
            settings.get(OFFICIAL_MEDIA_CATALOG_REVISION_KEY, "")
            if metadata_matches
            else ""
        ),
        "publishedAt": (
            settings.get(OFFICIAL_MEDIA_CATALOG_PUBLISHED_AT_KEY, "")
            if metadata_matches
            else ""
        ),
        "remoteUrl": settings.get(OFFICIAL_MEDIA_CATALOG_REMOTE_URL_KEY, ""),
        "lastError": settings.get(OFFICIAL_MEDIA_CATALOG_LAST_ERROR_KEY, ""),
    }


def save_official_media_catalog_auto_update(enabled: bool) -> dict[str, Any]:
    _write_many({OFFICIAL_MEDIA_CATALOG_AUTO_UPDATE_KEY: "1" if enabled else "0"})
    return get_official_media_catalog_update_status()


def get_official_media_catalog_remote_etag(source_url: str) -> str:
    settings = _read_all()
    if settings.get(OFFICIAL_MEDIA_CATALOG_REMOTE_URL_KEY) != str(source_url).strip():
        return ""
    payload, _source = _effective_official_media_catalog()
    if settings.get(OFFICIAL_MEDIA_CATALOG_SHA256_KEY) != _official_media_catalog_digest(
        payload
    ):
        return ""
    return settings.get(OFFICIAL_MEDIA_CATALOG_ETAG_KEY, "")


def record_official_media_catalog_check(
    *, source_url: str, etag: str = "", error: str = ""
) -> dict[str, Any]:
    values = {
        OFFICIAL_MEDIA_CATALOG_LAST_CHECKED_KEY: _now_iso(),
        OFFICIAL_MEDIA_CATALOG_REMOTE_URL_KEY: str(source_url or "").strip(),
        OFFICIAL_MEDIA_CATALOG_LAST_ERROR_KEY: str(error or "").strip()[:500],
        OFFICIAL_MEDIA_CATALOG_ETAG_KEY: str(etag or "").strip(),
    }
    _write_many(values)
    return get_official_media_catalog_update_status()


def install_official_media_catalog(
    payload: dict[str, Any],
    *,
    source_url: str,
    expected_sha256: str = "",
    revision: str = "",
    published_at: str = "",
    etag: str = "",
) -> tuple[bool, dict[str, Any]]:
    validated = _validate_official_media_catalog(payload)
    candidate_digest = _official_media_catalog_digest(validated)
    normalized_expected_digest = str(expected_sha256 or "").strip().lower()
    if normalized_expected_digest and candidate_digest != normalized_expected_digest:
        raise ValueError("official media catalog SHA256 does not match manifest")
    with _OFFICIAL_MEDIA_CATALOG_WRITE_LOCK:
        current, _source = _effective_official_media_catalog()
        candidate_version = _catalog_version(validated)
        current_version = _catalog_version(current)
        current_digest = _official_media_catalog_digest(current)
        if candidate_version < current_version:
            raise ValueError("official media catalog downgrade is not allowed")
        if candidate_version == current_version and candidate_digest != current_digest:
            raise ValueError(
                "official media catalog version already exists with different content"
            )
        updated = candidate_digest != current_digest
        if updated:
            cache_path = _official_media_catalog_cache_path()
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            temporary_path: Path | None = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode="w",
                    encoding="utf-8",
                    dir=cache_path.parent,
                    prefix=f".{cache_path.name}.",
                    suffix=".tmp",
                    delete=False,
                ) as temporary:
                    temporary.write(
                        json.dumps(validated, ensure_ascii=False, indent=2) + "\n"
                    )
                    temporary.flush()
                    os.fsync(temporary.fileno())
                    temporary_path = Path(temporary.name)
                temporary_path.replace(cache_path)
            finally:
                if temporary_path is not None:
                    temporary_path.unlink(missing_ok=True)
    _write_many(
        {
            OFFICIAL_MEDIA_CATALOG_LAST_CHECKED_KEY: _now_iso(),
            OFFICIAL_MEDIA_CATALOG_REMOTE_URL_KEY: str(source_url or "").strip(),
            OFFICIAL_MEDIA_CATALOG_ETAG_KEY: str(etag or "").strip(),
            OFFICIAL_MEDIA_CATALOG_REVISION_KEY: str(revision or "").strip(),
            OFFICIAL_MEDIA_CATALOG_PUBLISHED_AT_KEY: str(published_at or "").strip(),
            OFFICIAL_MEDIA_CATALOG_SHA256_KEY: candidate_digest,
            OFFICIAL_MEDIA_CATALOG_LAST_ERROR_KEY: "",
        }
    )
    return updated, get_official_media_catalog_update_status()


def get_official_media_model_mappings() -> dict[str, dict[str, Any]]:
    payload, _source = _effective_official_media_catalog()
    models = payload["mediaModels"]
    return {
        str(model): dict(item)
        for model, item in models.items()
        if str(model).strip() and isinstance(item, dict)
    }


def _media_model_catalog(
    mappings: dict[str, dict[str, Any]],
    media_type: str,
    *,
    provider: str | None = None,
    include_disabled: bool = False,
) -> list[dict[str, Any]]:
    from novelvideo.media_model_request_schema import (
        MEDIA_MODEL_CATALOG_TYPES,
        default_media_model_request,
        media_model_api_model,
        normalize_media_model_catalog_config,
    )

    wanted = str(media_type or "").strip().lower()
    if wanted not in MEDIA_MODEL_CATALOG_TYPES:
        return []
    result: list[dict[str, Any]] = []
    for model, item in mappings.items():
        if provider and item.get("provider") != provider:
            continue
        disabled = item.get("enabled") is False
        if item.get("mediaType") != wanted or (disabled and not include_disabled):
            continue
        config = item.get("config") if isinstance(item.get("config"), dict) else {}
        config = normalize_media_model_catalog_config(config)
        config.setdefault("request", default_media_model_request(wanted))
        gateway_model = str(item.get("upstreamModel") or model)
        api_model = media_model_api_model(
            wanted, gateway_model if wanted == "audio" else model
        )
        aliases = item.get("aliases") if isinstance(item.get("aliases"), list) else []
        result.append(
            {
                **config,
                "catalogId": model,
                "catalog_id": model,
                "id": model,
                "providerId": "newapi",
                "provider": "newapi",
                "apiModel": api_model,
                "api_model": api_model,
                "gatewayModel": gateway_model,
                "gateway_model": gateway_model,
                "aliases": [str(alias) for alias in aliases if str(alias).strip()],
                "label": str(item.get("label") or model),
                "sortOrder": int(item.get("sortOrder") or 100),
                **({"enabled": False} if disabled else {}),
            }
        )
    return sorted(result, key=lambda entry: (int(entry["sortOrder"]), str(entry["id"])))


def get_official_media_model_catalog(media_type: str) -> list[dict[str, Any]]:
    return _media_model_catalog(get_official_media_model_mappings(), media_type)


def get_bundled_media_model_catalog(media_type: str) -> list[dict[str, Any]]:
    """Read release-bundled capabilities without local settings or update caches."""
    payload = _read_official_media_catalog(_official_media_catalog_bundle_path())
    return _media_model_catalog(payload["mediaModels"], media_type)


def get_ce_media_model_catalog(
    media_type: str,
    *,
    provider: str | None = None,
    include_disabled: bool = False,
) -> list[dict[str, Any]]:
    """Expose CE-local media settings using the EE catalog response contract."""
    return _media_model_catalog(
        get_newapi_media_model_mappings(),
        media_type,
        provider=provider,
        include_disabled=include_disabled,
    )


def get_newapi_embedding_model_config() -> dict[str, Any]:
    settings = get_model_gateway_settings()
    return _decode_embedding_model_config(settings.get("custom_newapi_embedding_model"))


def save_newapi_embedding_model_config(
    *,
    provider: str,
    upstream_model: str,
    dimension: int | str,
    batch_size: int | str | None = None,
    send_dimensions: bool = True,
    channel_id: str = "",
) -> dict[str, Any]:
    normalized_provider = str(provider or "").strip().lower()
    normalized_upstream_model = str(upstream_model or "").strip()
    normalized_dimension = _int_setting(str(dimension), 0)
    normalized_batch_size = _int_setting(str(batch_size or ""), 0)
    if not normalized_provider:
        raise ValueError("provider is required for embedding model")
    if not normalized_upstream_model:
        raise ValueError("upstreamModel is required for embedding model")
    if normalized_dimension <= 0:
        raise ValueError("dimension must be positive")
    if batch_size not in (None, "") and normalized_batch_size <= 0:
        raise ValueError("batchSize must be positive")
    config = {
        "provider": normalized_provider,
        "upstreamModel": normalized_upstream_model,
        "dimension": normalized_dimension,
        "sendDimensions": True,
        "internalModel": "DC-cognee-embedding",
    }
    normalized_channel_id = str(channel_id or "").strip().lower()
    if normalized_channel_id:
        config["channelId"] = normalized_channel_id
    if normalized_batch_size > 0:
        config["batchSize"] = normalized_batch_size
    _write_many(
        {
            "custom_newapi_embedding_model": json.dumps(
                config,
                ensure_ascii=False,
                separators=(",", ":"),
            )
        }
    )
    return config


def build_newapi_embedding_model_status() -> dict[str, Any]:
    return get_newapi_embedding_model_config()


def build_newapi_provider_channels_status() -> list[dict[str, Any]]:
    return [
        {
            "id": channel["id"],
            "provider": channel["provider"],
            **({"name": channel["name"]} if channel.get("name") else {}),
            "type": channel.get("type", 0),
            "configured": bool(channel["upstreamKey"])
            or (
                channel["provider"] == "comfyui"
                and bool(channel["baseUrl"])
                and bool(channel.get("settings"))
            ),
            "upstreamKeyPreview": mask_secret(channel["upstreamKey"]),
            "baseUrl": channel["baseUrl"],
            "priority": channel.get("priority", 0),
            "settings": channel.get("settings", {}),
        }
        for channel in get_newapi_provider_channels()
    ]


_DIRECT_BASE_URL_VERSION_SUFFIXES = (
    "/v1",
    "/v1beta",
    "/v1beta/openai",
    "/v2",
    "/v3",
    "/v4",
    "/api/v1",
    "/api/v3",
    "/api/paas/v4",
    "/compatible-mode/v1",
    "/openai",
)


def _normalize_direct_channel_base_url(
    value: str | None,
    *,
    provider: str = "",
) -> str:
    from novelvideo.newapi_provisioner import PROVIDER_PRESETS

    clean_provider = str(provider or "").strip().lower()
    raw = str(value or "").strip().rstrip("/")
    if not raw and clean_provider in PROVIDER_PRESETS:
        raw = str(PROVIDER_PRESETS[clean_provider].get("base_url") or "").strip().rstrip("/")
    if not raw:
        return ""
    if clean_provider == "comfyui":
        return raw
    lowered = raw.lower()
    if clean_provider == "volcengine" and lowered == "https://ark.cn-beijing.volces.com":
        return f"{raw}/api/v3"
    if clean_provider == "zhipu" and lowered == "https://open.bigmodel.cn":
        return f"{raw}/api/paas/v4"
    if (
        clean_provider == "gemini"
        and lowered == "https://generativelanguage.googleapis.com"
    ):
        return f"{raw}/v1beta/openai"
    if any(lowered.endswith(suffix) for suffix in _DIRECT_BASE_URL_VERSION_SUFFIXES):
        return raw
    return f"{raw}/v1"


def set_direct_multi_channel_mode(enabled: bool) -> None:
    if not _uses_ce_gateway_settings():
        return
    _write_many({CUSTOM_GATEWAY_DIRECT_MODE_KEY: "1" if enabled else "0"})


def is_direct_multi_channel_mode(
    settings: Mapping[str, str] | None = None,
) -> bool:
    if not _uses_ce_gateway_settings():
        return False
    loaded = dict(settings) if settings is not None else get_model_gateway_settings()
    explicit = str(loaded.get(CUSTOM_GATEWAY_DIRECT_MODE_KEY) or "").strip()
    if explicit == "1":
        return True
    if explicit == "0":
        return False
    from novelvideo.newapi_provisioner import provisioner_enabled

    if not provisioner_enabled():
        has_channels = bool(
            _decode_provider_channels(loaded.get("custom_newapi_provider_channels"))
        )
        has_features = bool(
            _decode_feature_model_mappings(loaded.get(CUSTOM_FEATURE_MODEL_MAPPINGS_KEY))
        )
        return has_channels or has_features
    return False


def get_feature_model_mappings() -> dict[str, dict[str, str]]:
    if not _uses_ce_gateway_settings():
        return {}
    settings = get_model_gateway_settings()
    return _decode_feature_model_mappings(settings.get(CUSTOM_FEATURE_MODEL_MAPPINGS_KEY))


def save_feature_model_mappings(
    mappings: Mapping[str, Mapping[str, Any]],
    *,
    enable_direct_mode: bool | None = None,
    merge: bool = False,
) -> dict[str, dict[str, str]]:
    normalized: dict[str, dict[str, str]] = (
        dict(get_feature_model_mappings()) if merge else {}
    )
    for raw_key, item in mappings.items():
        if not isinstance(item, Mapping):
            continue
        canonical = normalize_feature_id(str(raw_key or ""))
        if not canonical:
            continue
        provider = str(item.get("provider") or "").strip().lower()
        upstream_model = str(item.get("upstreamModel") or "").strip()
        channel_id = str(item.get("channelId") or "").strip().lower()
        if channel_id and not provider:
            matched_channel = (
                get_newapi_provider_channel_by_id(channel_id)
                or get_newapi_provider_channel(channel_id)
            )
            if matched_channel:
                provider = matched_channel["provider"]
        if not provider and not channel_id:
            continue
        if not upstream_model:
            continue
        entry: dict[str, str] = {
            "provider": provider,
            "upstreamModel": upstream_model,
        }
        if channel_id:
            entry["channelId"] = channel_id
        normalized[canonical] = entry
    values: dict[str, str] = {
        CUSTOM_FEATURE_MODEL_MAPPINGS_KEY: json.dumps(
            normalized,
            ensure_ascii=False,
            separators=(",", ":"),
        )
    }
    if enable_direct_mode is not None:
        values[CUSTOM_GATEWAY_DIRECT_MODE_KEY] = "1" if enable_direct_mode else "0"
    _write_many(values)
    return normalized


def build_feature_model_mappings_status() -> dict[str, dict[str, str]]:
    return get_feature_model_mappings()


def _image_size_dialect_storage_key(endpoint: str, model: str) -> str:
    from urllib.parse import urlparse

    parsed = urlparse(str(endpoint or "").strip())
    host = (parsed.hostname or str(endpoint or "").strip()).strip().lower()
    model_key = str(model or "").strip().lower()
    if not host or not model_key:
        return ""
    return f"{host}|{model_key}"


def get_learned_image_size_dialect(endpoint: str, model: str) -> str:
    """Return persisted third-party image ``size`` dialect for ``(endpoint, model)``."""
    if not _uses_ce_gateway_settings():
        return ""
    storage_key = _image_size_dialect_storage_key(endpoint, model)
    if not storage_key:
        return ""
    try:
        raw = get_model_gateway_settings().get(CUSTOM_IMAGE_SIZE_DIALECTS_KEY)
        if not raw:
            return ""
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            return ""
        value = str(parsed.get(storage_key) or "").strip().lower()
        return value if value in _VALID_IMAGE_SIZE_DIALECTS else ""
    except Exception:
        return ""


def save_learned_image_size_dialect(endpoint: str, model: str, dialect: str) -> None:
    """Persist a successfully negotiated third-party image ``size`` dialect in CE."""
    if not _uses_ce_gateway_settings():
        return
    clean_dialect = str(dialect or "").strip().lower()
    if clean_dialect not in _VALID_IMAGE_SIZE_DIALECTS:
        return
    storage_key = _image_size_dialect_storage_key(endpoint, model)
    if not storage_key:
        return
    try:
        raw = get_model_gateway_settings().get(CUSTOM_IMAGE_SIZE_DIALECTS_KEY)
        parsed = json.loads(raw) if raw else {}
        mapping = (
            {
                str(k): str(v)
                for k, v in parsed.items()
                if isinstance(k, str) and str(v) in _VALID_IMAGE_SIZE_DIALECTS
            }
            if isinstance(parsed, dict)
            else {}
        )
        if mapping.get(storage_key) == clean_dialect:
            return
        mapping.pop(storage_key, None)
        mapping[storage_key] = clean_dialect
        while len(mapping) > _MAX_LEARNED_IMAGE_SIZE_DIALECTS:
            mapping.pop(next(iter(mapping)))
        _write_many(
            {
                CUSTOM_IMAGE_SIZE_DIALECTS_KEY: json.dumps(
                    mapping,
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
            }
        )
    except Exception:
        return


def resolve_channel_proxy_mode(
    *,
    channel_id: str = "",
    provider: str = "",
) -> str:
    """Return normalized ``proxyMode`` for the matching provider channel."""
    if not _uses_ce_gateway_settings():
        return PROXY_MODE_INHERIT
    channels = get_newapi_provider_channels()
    wanted_id = str(channel_id or "").strip().lower()
    wanted_provider = str(provider or "").strip().lower()
    if wanted_id:
        for channel in channels:
            if channel["id"] == wanted_id:
                return channel_proxy_mode(channel)
    if wanted_provider:
        for channel in channels:
            if channel["provider"] == wanted_provider:
                return channel_proxy_mode(channel)
    return PROXY_MODE_INHERIT


def resolve_channel_credentials(
    *,
    channel_id: str = "",
    provider: str = "",
) -> tuple[str, str, str, str]:
    """Return ``(normalized_base_url, api_key, channel_id, provider)`` for a channel."""
    if not _uses_ce_gateway_settings():
        return ("", "", "", str(provider or "").strip().lower())
    channels = get_newapi_provider_channels()
    wanted_id = str(channel_id or "").strip().lower()
    wanted_provider = str(provider or "").strip().lower()
    matched: dict[str, Any] | None = None
    if wanted_id:
        for channel in channels:
            if channel["id"] == wanted_id and (
                channel["upstreamKey"]
                or (channel["provider"] == "comfyui" and channel["baseUrl"])
            ):
                matched = channel
                break
    if matched is None and wanted_provider:
        for channel in channels:
            if channel["provider"] == wanted_provider and (
                channel["upstreamKey"]
                or (channel["provider"] == "comfyui" and channel["baseUrl"])
            ):
                matched = channel
                break
    if matched is None:
        return ("", "", "", wanted_provider)
    resolved_provider = matched["provider"]
    base_url = _normalize_direct_channel_base_url(
        matched.get("baseUrl", ""),
        provider=resolved_provider,
    )
    return (base_url, matched.get("upstreamKey", ""), matched["id"], resolved_provider)


def _media_bound_channel_refs() -> tuple[set[str], set[str]]:
    bound_channel_ids: set[str] = set()
    bound_providers_without_id: set[str] = set()
    for item in get_newapi_media_model_mappings().values():
        cid = str(item.get("channelId") or "").strip().lower()
        if cid:
            bound_channel_ids.add(cid)
        elif item.get("provider"):
            bound_providers_without_id.add(str(item["provider"]).strip().lower())
    return bound_channel_ids, bound_providers_without_id


def resolve_direct_llm_channel_fallback(
    *,
    prefer_feature: str = "",
) -> tuple[str, str, str, str, str]:
    """Resolve ``(base_url, api_key, model, channel_id, provider)`` in direct mode."""
    mappings = get_feature_model_mappings()
    preferred_order: list[str] = []
    canonical_prefer = normalize_feature_id(prefer_feature)
    if canonical_prefer:
        preferred_order.append(canonical_prefer)
    for key in ("FREEZONE_TEXT_WRITER", "HERMES", "SCENE_BUILD"):
        if key not in preferred_order:
            preferred_order.append(key)
    for key in mappings:
        if key not in preferred_order:
            preferred_order.append(key)
    for feature_id in preferred_order:
        mapping = mappings.get(feature_id)
        if not mapping:
            continue
        upstream_model = str(mapping.get("upstreamModel") or "").strip()
        if not upstream_model:
            continue
        base_url, api_key, channel_id, provider = resolve_channel_credentials(
            channel_id=mapping.get("channelId", ""),
            provider=mapping.get("provider", ""),
        )
        if base_url and api_key:
            return (
                base_url,
                api_key,
                upstream_model,
                channel_id,
                provider,
            )

    settings = get_model_gateway_settings()
    if (
        is_direct_multi_channel_mode(settings)
        and normalize_gateway_mode(settings.get("model_gateway_mode")) == MODE_CUSTOM
        and normalize_custom_llm_mode(settings.get("custom_llm_mode"))
        != CUSTOM_LLM_MODE_RELAYCLAW_BRAINCLAW
        and normalize_agent_llm_mode(settings.get("agent_llm_mode"))
        == AGENT_LLM_MODE_THIRD_PARTY
    ):
        agent_base = normalize_relay_base_url(settings.get("agent_llm_base_url", ""))
        agent_key = normalize_api_key(settings.get("agent_llm_api_key", ""))
        agent_model = str(settings.get("agent_llm_model", "")).strip()
        if agent_base and agent_key and agent_model:
            matched_id = "third_party"
            matched_provider = "openai"
            for channel in get_newapi_provider_channels():
                if channel["provider"] == "comfyui":
                    continue
                ch_base = _normalize_direct_channel_base_url(
                    channel.get("baseUrl", ""),
                    provider=channel["provider"],
                )
                if ch_base == agent_base and channel.get("upstreamKey") == agent_key:
                    matched_id = channel["id"]
                    matched_provider = channel["provider"]
                    break
            return (agent_base, agent_key, agent_model, matched_id, matched_provider)

    bound_ids, bound_providers = _media_bound_channel_refs()
    non_media_candidates: list[tuple[str, str, str, str, str]] = []
    media_candidates: list[tuple[str, str, str, str, str]] = []
    for channel in get_newapi_provider_channels():
        if channel["provider"] == "comfyui" or not channel.get("upstreamKey"):
            continue
        base_url = _normalize_direct_channel_base_url(
            channel.get("baseUrl", ""),
            provider=channel["provider"],
        )
        if not base_url:
            continue
        entry = (
            base_url,
            channel["upstreamKey"],
            "",
            channel["id"],
            channel["provider"],
        )
        is_media_bound = (
            channel["id"] in bound_ids
            or channel["provider"] in bound_providers
        )
        if is_media_bound:
            media_candidates.append(entry)
        else:
            non_media_candidates.append(entry)
    if non_media_candidates:
        return non_media_candidates[0]
    if media_candidates:
        return media_candidates[0]
    return ("", "", "", "", "")


def resolve_direct_media_gateway_target(
    model_id: str,
    media_type: str = "",
) -> DirectMediaGatewayTarget | None:
    """Resolve a direct upstream target for a configured custom media model."""
    if not _uses_ce_gateway_settings():
        return None
    settings = get_model_gateway_settings()
    if normalize_gateway_mode(settings.get("model_gateway_mode")) != MODE_CUSTOM:
        return None
    if not is_direct_multi_channel_mode(settings):
        return None
    wanted = str(model_id or "").strip()
    if not wanted:
        return None
    catalog_id = wanted[len("newapi_") :] if wanted.startswith("newapi_") else wanted
    wanted_type = str(media_type or "").strip().lower()
    mappings = get_newapi_media_model_mappings()

    matched_key = ""
    matched_item: dict[str, Any] | None = None
    for candidate in (catalog_id, wanted):
        item = mappings.get(candidate)
        if isinstance(item, dict) and (
            not wanted_type or str(item.get("mediaType") or "").lower() in {"", wanted_type}
        ):
            matched_key = candidate
            matched_item = item
            break
    if matched_item is None:
        for key, item in mappings.items():
            if not isinstance(item, dict):
                continue
            item_type = str(item.get("mediaType") or "").strip().lower()
            if wanted_type and item_type and item_type != wanted_type:
                continue
            aliases = item.get("aliases") if isinstance(item.get("aliases"), list) else []
            upstream = str(item.get("upstreamModel") or "").strip()
            if catalog_id in aliases or wanted in aliases or upstream == catalog_id:
                matched_key = key
                matched_item = item
                break
    if matched_item is None:
        return None
    if str(matched_item.get("provider") or "").strip().lower() == "comfyui":
        return None
    base_url, api_key, channel_id, provider = resolve_channel_credentials(
        channel_id=str(matched_item.get("channelId") or ""),
        provider=str(matched_item.get("provider") or ""),
    )
    if not base_url or not api_key:
        return None
    upstream_model = str(matched_item.get("upstreamModel") or matched_key or catalog_id).strip()
    return DirectMediaGatewayTarget(
        model=matched_key or catalog_id,
        upstream_model=upstream_model,
        base_url=base_url,
        api_key=api_key,
        provider=provider,
        channel_id=channel_id,
        mapping=dict(matched_item),
        proxy_mode=resolve_channel_proxy_mode(
            channel_id=channel_id,
            provider=provider,
        ),
    )


def resolve_default_direct_audio_model() -> str:
    """Return the first enabled custom audio catalog model id when direct mode is active."""
    if not is_direct_multi_channel_mode():
        return ""
    catalog = get_ce_media_model_catalog("audio")
    if not catalog:
        return ""
    return str(catalog[0].get("id") or "").strip()


def fetch_direct_channel_models(
    *,
    channel_id: str = "",
    provider: str = "",
    base_url: str = "",
    api_key: str = "",
    proxy_mode: str | None = None,
    timeout_seconds: float = 15.0,
) -> list[str]:
    """Fetch ``GET /models`` directly from an upstream provider/relay channel."""
    saved_base, saved_key, saved_cid, resolved_provider = resolve_channel_credentials(
        channel_id=channel_id,
        provider=provider,
    )
    effective_provider = str(provider or resolved_provider or "").strip().lower()
    effective_base = _normalize_direct_channel_base_url(
        base_url or saved_base,
        provider=effective_provider,
    )
    effective_key = normalize_api_key(api_key) or normalize_api_key(saved_key)
    effective_proxy_mode = (
        normalize_proxy_mode(proxy_mode)
        if proxy_mode is not None
        else resolve_channel_proxy_mode(
            channel_id=channel_id or saved_cid,
            provider=effective_provider,
        )
    )
    return _fetch_openai_compatible_models(
        effective_base,
        effective_key,
        proxy_mode=effective_proxy_mode,
        timeout_seconds=timeout_seconds,
    )


def save_media_relay_config(
    *,
    provider: str,
    ttl_seconds: int,
    endpoint: str = "",
    bucket: str = "",
    access_key_id: str = "",
    access_key_secret: str = "",
    cloud_name: str = "",
    cloudinary_api_key: str = "",
    cloudinary_api_secret: str = "",
    cloudinary_folder: str = "",
    s3_endpoint: str | None = None,
    s3_bucket: str | None = None,
    s3_access_key_id: str | None = None,
    s3_access_key_secret: str | None = None,
    s3_region: str | None = None,
    s3_path_style: bool | None = None,
) -> None:
    _write_many(
        {
            "media_relay_provider": str(provider or "").strip().lower(),
            "media_relay_ttl_seconds": str(int(ttl_seconds)),
            "oss_relay_endpoint": str(endpoint or "").strip(),
            "oss_relay_bucket": str(bucket or "").strip(),
            "oss_relay_ak": str(access_key_id or "").strip(),
            "oss_relay_sk": str(access_key_secret or "").strip(),
            "cloudinary_relay_cloud_name": str(cloud_name or "").strip(),
            "cloudinary_relay_api_key": str(cloudinary_api_key or "").strip(),
            "cloudinary_relay_api_secret": str(cloudinary_api_secret or "").strip(),
            "cloudinary_relay_folder": str(cloudinary_folder or "").strip().strip("/"),
            **{
                f"s3_relay_{name}": value.strip()
                for name, value in {
                    "endpoint": s3_endpoint,
                    "bucket": s3_bucket,
                    "ak": s3_access_key_id,
                    "sk": s3_access_key_secret,
                    "region": s3_region,
                    "path_style": None if s3_path_style is None else str(int(s3_path_style)),
                }.items()
                if value is not None
            },
        }
    )


def get_model_gateway_settings() -> dict[str, str]:
    data = _read_all() if _uses_ce_gateway_settings() else {}
    data.setdefault("model_gateway_mode", MODE_CUSTOM)
    if _uses_ce_gateway_settings():
        data.setdefault("custom_llm_mode", CUSTOM_LLM_MODE_ADVANCED)
    return data


def get_effective_newapi_config(
    *,
    explicit_config: EffectiveNewApiConfig | None = None,
    official_base_url: str | None = None,
    official_api_key: str | None = None,
) -> EffectiveNewApiConfig:
    if explicit_config is not None:
        if type(explicit_config) is not EffectiveNewApiConfig:
            raise TypeError("explicit_config must be an EffectiveNewApiConfig")
        return explicit_config
    if not _uses_ce_gateway_settings():
        return EffectiveNewApiConfig(
            mode=MODE_OFFICIAL,
            source="environment",
            base_url=normalize_relay_base_url(
                os.environ.get("NEWAPI_BASE_URL", "") or official_base_url or ""
            ),
            api_key=normalize_api_key(
                official_api_key
                if official_api_key is not None
                else os.environ.get("NEWAPI_API_KEY", "")
            ),
        )

    settings = get_model_gateway_settings()
    mode = normalize_gateway_mode(settings.get("model_gateway_mode"))
    return get_ce_newapi_config_for_mode(mode)


def get_ce_newapi_config_for_mode(mode: str) -> EffectiveNewApiConfig:
    """Return CE credentials for one gateway without changing the active mode.

    Embedding projects can remain bound to the gateway that created their vector
    space even when the installation's general model gateway is switched later.
    """

    if not _uses_ce_gateway_settings():
        raise RuntimeError("CE model gateway settings are not available in EE")

    settings = get_model_gateway_settings()
    mode = normalize_gateway_mode(mode)
    if mode == MODE_CUSTOM:
        if is_direct_multi_channel_mode(settings):
            fb_base, fb_key, _fb_model, _fb_id, _fb_provider = (
                resolve_direct_llm_channel_fallback()
            )
            return EffectiveNewApiConfig(
                mode=MODE_CUSTOM,
                source="custom_direct",
                base_url=fb_base,
                api_key=fb_key,
            )
        return EffectiveNewApiConfig(
            mode=MODE_CUSTOM,
            source="custom",
            base_url=normalize_relay_base_url(
                settings.get("custom_newapi_base_url", "")
            ),
            api_key=normalize_api_key(settings.get("custom_newapi_api_key", "")),
        )
    db_official_api_key = normalize_api_key(settings.get("official_newapi_api_key", ""))
    db_official_base_url = normalize_relay_base_url(
        settings.get("official_newapi_base_url", "")
    )
    return EffectiveNewApiConfig(
        mode=mode,
        source="hybrid" if mode == MODE_HYBRID else "official",
        base_url=db_official_base_url,
        api_key=db_official_api_key,
    )


def _is_official_relay_url(
    base_url: str, official_base_url: str | None = None
) -> bool:
    """Whether a base URL is the operator-configured official relay endpoint.

    Compared after normalisation so a trailing slash or a missing /v1 does
    not decide whether a credential may travel. Empty on either side never
    matches: there is no default relay, so an unconfigured endpoint is not
    "the official one". When ``official_base_url`` is omitted it is read
    from the gateway settings (the BrainClaw save route calls this form).
    """
    if official_base_url is None:
        try:
            official_base_url = get_model_gateway_settings().get(
                "official_newapi_base_url", ""
            )
        except Exception:
            official_base_url = ""
    official = normalize_relay_base_url(official_base_url or "")
    if not official:
        return False
    return normalize_relay_base_url(base_url or "") == official


def is_official_relay_base_url(base_url: str | None) -> bool:
    """Whether a base URL is the operator-run RelayClaw relay endpoint.

    Only the official relay serves the "brainclaw" model. Any other host —
    a third-party relay the operator pointed the Official channel at, or a
    local gateway — must use a text model that exists on that gateway
    (``official_text_model``), never "brainclaw".
    """
    normalized = normalize_relay_base_url(base_url)
    if not normalized:
        return False
    return normalized.lower() == normalize_relay_base_url(
        OFFICIAL_RELAY_BASE_URL
    ).lower()


def get_effective_llm_config(
    feature_key: str | None = None,
    *,
    default_model: str | None = None,
) -> EffectiveLlmConfig:
    """Resolve LLM independently from media and embedding gateways."""
    if not _uses_ce_gateway_settings():
        base_url = normalize_relay_base_url(os.environ.get("NEWAPI_BASE_URL", ""))
        api_key = normalize_api_key(os.environ.get("NEWAPI_API_KEY", ""))
        # EE has no settings database and no default relay, so an
        # environment-provided endpoint is never the "official" one.
        is_brainclaw = False
        return EffectiveLlmConfig(
            mode=MODE_OFFICIAL if is_brainclaw else MODE_CUSTOM,
            source="environment",
            base_url=base_url,
            api_key=api_key,
            model="brainclaw" if is_brainclaw else "",
            is_brainclaw=is_brainclaw,
        )

    settings = get_model_gateway_settings()
    gateway_mode = normalize_gateway_mode(settings.get("model_gateway_mode"))
    custom_llm_mode = normalize_custom_llm_mode(settings.get("custom_llm_mode"))
    official_base_url = normalize_relay_base_url(
        settings.get("official_newapi_base_url", "")
    )
    if gateway_mode in {MODE_OFFICIAL, MODE_HYBRID}:
        # "brainclaw" only exists on the official RelayClaw relay. When the
        # operator pointed the Official channel at a third-party gateway,
        # sending "brainclaw" makes every text route fail with
        # model_not_found on that gateway, so use the text model resolved
        # for that gateway instead (see test_official_gateway). An empty
        # URL means the channel is not configured yet, which keeps the
        # historical brainclaw default so an unconfigured channel still
        # reports the same model it always did.
        official_is_relay = (
            not official_base_url or is_official_relay_base_url(official_base_url)
        )
        text_model = (
            "brainclaw"
            if official_is_relay
            else str(settings.get("official_text_model", "")).strip()
        )
        return EffectiveLlmConfig(
            mode=gateway_mode,
            source="hybrid" if gateway_mode == MODE_HYBRID else "official",
            base_url=official_base_url,
            api_key=normalize_api_key(settings.get("official_newapi_api_key", "")),
            model=text_model,
            is_brainclaw=official_is_relay,
        )
    if custom_llm_mode == CUSTOM_LLM_MODE_RELAYCLAW_BRAINCLAW:
        brainclaw_base_url = normalize_relay_base_url(
            settings.get("brainclaw_newapi_base_url", "")
        )
        # The official key may only be reused when the endpoint is the official
        # one. Falling back unconditionally sends a RelayClaw credential to
        # whatever host the operator typed — a third party, or a local gateway
        # that logs it — and nothing in the request looks wrong: billing,
        # audit and tenant attribution all follow a key the operator never
        # meant to expose there.
        brainclaw_api_key = normalize_api_key(
            settings.get("brainclaw_newapi_api_key", "")
            or (settings.get("official_newapi_api_key", "")
                if _is_official_relay_url(brainclaw_base_url, official_base_url) else "")
        )
        return EffectiveLlmConfig(
            mode=CUSTOM_LLM_MODE_RELAYCLAW_BRAINCLAW,
            source=(
                "custom"
                if settings.get("brainclaw_newapi_base_url", "")
                or settings.get("brainclaw_newapi_api_key", "")
                else "official"
            ),
            base_url=brainclaw_base_url,
            api_key=brainclaw_api_key,
            model="brainclaw",
            is_brainclaw=True,
        )
    if is_direct_multi_channel_mode(settings):
        feature_id = normalize_feature_id(feature_key or default_model)
        feature_mappings = _decode_feature_model_mappings(
            settings.get(CUSTOM_FEATURE_MODEL_MAPPINGS_KEY)
        )
        mapping = feature_mappings.get(feature_id) if feature_id else None
        if mapping:
            ch_base, ch_key, ch_id, ch_provider = resolve_channel_credentials(
                channel_id=mapping.get("channelId", ""),
                provider=mapping.get("provider", ""),
            )
            upstream_model = str(mapping.get("upstreamModel") or "").strip()
            if ch_base and ch_key and upstream_model:
                return EffectiveLlmConfig(
                    mode=CUSTOM_LLM_MODE_ADVANCED,
                    source="custom_direct",
                    base_url=ch_base,
                    api_key=ch_key,
                    model=upstream_model,
                    is_brainclaw=False,
                    provider=ch_provider,
                    channel_id=ch_id,
                    proxy_mode=resolve_channel_proxy_mode(
                        channel_id=ch_id,
                        provider=ch_provider,
                    ),
                )
        fb_base, fb_key, fb_model, fb_id, fb_provider = (
            resolve_direct_llm_channel_fallback(prefer_feature=feature_id)
        )
        return EffectiveLlmConfig(
            mode=CUSTOM_LLM_MODE_ADVANCED,
            source="custom_direct",
            base_url=fb_base,
            api_key=fb_key,
            model=fb_model,
            is_brainclaw=False,
            provider=fb_provider,
            channel_id=fb_id,
            proxy_mode=resolve_channel_proxy_mode(
                channel_id=fb_id,
                provider=fb_provider,
            ),
        )
    custom = get_ce_newapi_config_for_mode(MODE_CUSTOM)
    return EffectiveLlmConfig(
        mode=CUSTOM_LLM_MODE_ADVANCED,
        source=custom.source,
        base_url=custom.base_url,
        api_key=custom.api_key,
        model="",
        is_brainclaw=False,
    )


# Substrings that mark a model as a chat/text model when picking one from a
# third-party gateway's model list. Anything that looks like an image,
# video, audio, embedding or rerank model is skipped first.
_TEXT_MODEL_HINTS = (
    "gpt",
    "claude",
    "gemini",
    "deepseek",
    "qwen",
    "grok",
    "llama",
    "mistral",
    "chat",
    "kimi",
    "doubao",
)
_NON_TEXT_MODEL_HINTS = (
    "image",
    "video",
    "audio",
    "embedding",
    "embed",
    "tts",
    "whisper",
    "rerank",
    "reranker",
)


def _fetch_openai_compatible_models(
    base_url: str,
    api_key: str,
    *,
    proxy_mode: str | None = None,
    timeout_seconds: float = 15.0,
) -> list[str]:
    import httpx

    base = str(base_url or "").strip().rstrip("/")
    if not base:
        raise ValueError("网关地址为空，请先填写网关地址")
    if not normalize_api_key(api_key):
        raise ValueError("网关密钥为空，请先填写网关密钥")
    url = f"{base}/models"
    try:
        with build_httpx_client(timeout=timeout_seconds, proxy_mode=proxy_mode) as client:
            response = client.get(
                url,
                headers={"Authorization": f"Bearer {api_key}"},
            )
    except httpx.TimeoutException as exc:
        raise ValueError(f"连接网关超时（{base}），请检查地址是否可达") from exc
    except httpx.HTTPError as exc:
        detail = format_transport_error(exc, url=url, proxy_mode=proxy_mode)
        raise ValueError(f"连接网关失败（{base}）：{detail}") from exc
    except Exception as exc:
        # e.g. httpx.InvalidURL from a malformed proxy env at Client
        # construction: still a "cannot reach the gateway" failure, and the
        # save-time probe is best-effort, so report it instead of raising.
        detail = format_transport_error(exc, url=url, proxy_mode=proxy_mode)
        raise ValueError(f"连接网关失败（{base}）：{detail}") from exc
    if response.status_code == 401:
        raise ValueError("网关拒绝了该密钥（401），请检查密钥是否正确")
    if response.status_code == 403:
        raise ValueError("网关拒绝了该请求（403），请检查密钥权限")
    if response.status_code >= 400:
        raise ValueError(f"网关返回错误（{response.status_code}），请检查地址与密钥")
    try:
        payload = response.json()
    except ValueError as exc:
        raise ValueError("网关返回的不是有效的模型列表") from exc
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list):
        raise ValueError("网关返回的不是有效的模型列表")
    return [
        str(item.get("id", "")).strip()
        for item in data
        if isinstance(item, dict) and str(item.get("id", "")).strip()
    ]


def fetch_gateway_text_models(
    base_url: str,
    api_key: str,
    *,
    proxy_mode: str | None = None,
    timeout_seconds: float = 15.0,
) -> list[str]:
    """List the model ids a gateway serves, via its OpenAI-compatible list.

    Uses a dedicated client configured by the unified HTTP proxy policy. Raises
    ``ValueError`` with a plain-language reason when the gateway cannot be
    reached, the key is rejected, or the response is not a model list.
    """
    return _fetch_openai_compatible_models(
        normalize_relay_base_url(base_url),
        api_key,
        proxy_mode=proxy_mode,
        timeout_seconds=timeout_seconds,
    )


def pick_gateway_text_model(models: list[str]) -> str:
    """Pick a text model from a gateway's model list.

    Prefers ids that look like chat models and skips image/video/audio,
    embedding and rerank models. Falls back to the first id when nothing
    matches, and to "" when the list is empty.
    """
    if not models:
        return ""
    lowered = [(model, model.lower()) for model in models]
    for model, low in lowered:
        if any(hint in low for hint in _NON_TEXT_MODEL_HINTS):
            continue
        if any(hint in low for hint in _TEXT_MODEL_HINTS):
            return model
    for model, low in lowered:
        if not any(hint in low for hint in _NON_TEXT_MODEL_HINTS):
            return model
    return models[0]


# P0-1: app-startup / settings-open connection self-check. Auth-only probe:
# GET /v1/models with the saved key, never a generation. Short timeout so
# the UI never waits on a dead gateway.
GATEWAY_PROBE_TIMEOUT_SECONDS = 4.0


def probe_model_gateway(
    base_url: str,
    api_key: str,
    *,
    model: str = "",
    proxy_mode: str | None = None,
    timeout_seconds: float = GATEWAY_PROBE_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Probe a saved gateway with a cheap auth-only call.

    Returns ``{"status", "model", "message"}`` where status is ``ok``,
    ``auth_invalid`` (upstream 401/403), ``unreachable`` (network, timeout
    or any other failure) or ``unconfigured`` (no base URL / key). Never
    raises: every failure mode maps to a status, so the settings UI can
    always render a banner instead of waiting for a generation to fail.
    """
    import httpx

    def _probe_result(
        status: str,
        resolved_model: str | None,
        code: str,
        text: str,
        **params: Any,
    ) -> dict[str, Any]:
        msg = lmsg(code, text, **params)
        result: dict[str, Any] = {
            "status": status,
            "model": resolved_model,
            "message": message_text(msg),
            "message_code": msg.code,
        }
        if msg.params:
            result["message_params"] = dict(msg.params)
        return result

    base = normalize_relay_base_url(base_url)
    if not base or not normalize_api_key(api_key):
        return _probe_result(
            "unconfigured",
            None,
            "settings.gateway.probe.unconfigured",
            "未配置模型网关，请先在设置中配置网关",
        )
    probe_url = f"{base}/models"
    try:
        with build_httpx_client(timeout=timeout_seconds, proxy_mode=proxy_mode) as client:
            response = client.get(
                probe_url,
                headers={"Authorization": f"Bearer {api_key}"},
            )
    except httpx.TimeoutException:
        return _probe_result(
            "unreachable",
            None,
            "settings.gateway.probe.timeout",
            f"连接网关超时（{base}），请检查网络与地址",
            base=base,
        )
    except httpx.HTTPError as exc:
        detail = format_transport_error(exc, url=probe_url, proxy_mode=proxy_mode)
        return _probe_result(
            "unreachable",
            None,
            "settings.gateway.probe.unreachable",
            f"无法连接网关（{base}）：{detail}",
            base=base,
            detail=detail,
        )
    except Exception as exc:
        # Client construction itself can fail (e.g. httpx.InvalidURL from a
        # malformed proxy env). The probe never raises: any such failure is
        # "unreachable" with the reason attached.
        detail = format_transport_error(exc, url=probe_url, proxy_mode=proxy_mode)
        return _probe_result(
            "unreachable",
            None,
            "settings.gateway.probe.unreachable",
            f"无法连接网关（{base}）：{detail}",
            base=base,
            detail=detail,
        )
    if response.status_code in (401, 403):
        return _probe_result(
            "auth_invalid",
            None,
            "settings.gateway.probe.authInvalid",
            f"网关 Key 已失效（{response.status_code}），请在设置中更换 Key",
            statusCode=response.status_code,
        )
    if response.status_code >= 400:
        return _probe_result(
            "unreachable",
            None,
            "settings.gateway.probe.httpError",
            f"网关返回错误（{response.status_code}），请检查地址与密钥",
            statusCode=response.status_code,
        )
    try:
        payload = response.json()
    except ValueError:
        return _probe_result(
            "unreachable",
            None,
            "settings.gateway.probe.invalidPayload",
            "网关返回的不是有效的模型列表",
        )
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list):
        return _probe_result(
            "unreachable",
            None,
            "settings.gateway.probe.invalidPayload",
            "网关返回的不是有效的模型列表",
        )
    models = [
        str(item.get("id", "")).strip()
        for item in data
        if isinstance(item, dict) and str(item.get("id", "")).strip()
    ]
    resolved = str(model or "").strip() or pick_gateway_text_model(models)
    if not resolved:
        return _probe_result(
            "ok",
            None,
            "settings.gateway.probe.noTextModel",
            "网关连接正常，但该网关没有可用的文字模型",
        )
    return _probe_result(
        "ok",
        resolved,
        "settings.gateway.probe.ok",
        f"网关连接正常，文本模型为 {resolved}",
        model=resolved,
    )


# P1-7: media-type hints for classifying a third-party gateway's /v1/models
# ids. Anything without a media hint is a text (or unknown) model and stays
# out of the media catalog.
_MEDIA_MODEL_IMAGE_HINTS = (
    "image",
    "img",
    "gpt-image",
    "seedream",
    "nano-banana",
    "banana",
    "flux",
    "dall",
    "midjourney",
    "imagen",
    "qwen-image",
    "doubao-image",
    "kolors",
    "stable-diffusion",
    "picture",
    "draw",
    "lingshan-g",
    "lingshan-nb",
    "gemini-image",
)
_MEDIA_MODEL_VIDEO_HINTS = (
    "video",
    "seedance",
    "veo",
    "sora",
    "kling",
    "runway",
    "pika",
    "minimax",
    "hailuo",
    "wan",
    "ltx",
    "cogvideo",
    "luma",
    "dreamina",
    "jimeng",
    "i2v",
    "t2v",
    "v2v",
    "r2v",
)
_MEDIA_MODEL_AUDIO_HINTS = (
    "audio",
    "tts",
    "whisper",
    "music",
    "index-tts",
    "lingshan-mu",
    "speech",
    "voice",
)


def classify_gateway_media_model(model_id: str) -> str | None:
    """Return the media type for a gateway model id, or None if not media."""
    lowered = str(model_id or "").strip().lower()
    if not lowered:
        return None
    if any(hint in lowered for hint in _MEDIA_MODEL_IMAGE_HINTS):
        return "image"
    if any(hint in lowered for hint in _MEDIA_MODEL_VIDEO_HINTS):
        return "video"
    if any(hint in lowered for hint in _MEDIA_MODEL_AUDIO_HINTS):
        return "audio"
    return None


def build_gateway_media_catalog(
    base_url: str,
    api_key: str,
    *,
    timeout_seconds: float = 5.0,
) -> tuple[list[dict[str, Any]], str | None]:
    """Fetch a third-party gateway's /v1/models as the media catalog.

    Returns ``(entries, error)``: on any probe failure ``entries`` is empty
    and ``error`` carries the plain-language reason, so the caller can fall
    back to the bundled catalog and flag it. Never triggers a generation.
    """
    try:
        model_ids = fetch_gateway_text_models(
            base_url, api_key, timeout_seconds=timeout_seconds
        )
    except Exception as exc:
        return [], str(exc)
    entries: list[dict[str, Any]] = []
    for model_id in model_ids:
        media_type = classify_gateway_media_model(model_id)
        if media_type is None:
            continue
        entries.append(
            {
                "id": model_id,
                "label": model_id,
                "mediaType": media_type,
                "provider": "newapi",
                "upstreamModel": model_id,
                "source": "gateway",
            }
        )
    return entries, None


def get_bundled_media_catalog_entries() -> list[dict[str, Any]]:
    """Bundled official media catalog as frontend-facing entries."""
    entries: list[dict[str, Any]] = []
    for model, item in get_official_media_model_mappings().items():
        entries.append(
            {
                "id": model,
                "label": str(item.get("label") or model),
                "mediaType": str(item.get("mediaType") or ""),
                "provider": "newapi",
                "upstreamModel": str(item.get("upstreamModel") or model),
                "source": "bundled",
                "sortOrder": int(item.get("sortOrder") or 100),
            }
        )
    return sorted(entries, key=lambda entry: (entry["sortOrder"], entry["id"]))


def test_official_gateway(
    base_url: str,
    api_key: str,
    *,
    text_model: str | None = None,
) -> dict[str, Any]:
    """Test an Official-channel gateway and resolve its text model.

    The official RelayClaw relay needs no live call: its text model is
    always "brainclaw". A third-party gateway gets a real ``/v1/models``
    probe: the caller's ``text_model`` is validated against the list, or
    one is picked automatically. The result is best-effort — a failed
    probe never raises, so saving a gateway config is never blocked by a
    temporarily unreachable gateway; the caller reports ``ok: False`` and
    the UI warns instead.
    """
    if is_official_relay_base_url(base_url):
        return {
            "ok": True,
            "model": "brainclaw",
            "brainclaw": True,
            "modelCount": None,
            "error": None,
        }
    try:
        models = fetch_gateway_text_models(base_url, api_key)
    except ValueError as exc:
        return {
            "ok": False,
            "model": None,
            "brainclaw": False,
            "modelCount": None,
            "error": str(exc),
        }
    requested = str(text_model or "").strip()
    if requested:
        if requested not in models:
            return {
                "ok": False,
                "model": None,
                "brainclaw": False,
                "modelCount": len(models),
                "error": f"模型 {requested} 不在该网关上，请从网关的模型列表中选择",
            }
        return {
            "ok": True,
            "model": requested,
            "brainclaw": False,
            "modelCount": len(models),
            "error": None,
        }
    picked = pick_gateway_text_model(models)
    if not picked:
        return {
            "ok": False,
            "model": None,
            "brainclaw": False,
            "modelCount": 0,
            "error": "该网关没有可用的文字模型",
        }
    return {
        "ok": True,
        "model": picked,
        "brainclaw": False,
        "modelCount": len(models),
        "error": None,
    }


def invoke_effective_llm_config(
    fn: Any,
    *,
    feature_key: str | None = None,
    default_model: str | None = None,
) -> Any:
    """Invoke ``get_effective_llm_config`` cleanly even when tests patch a 0-arg stub."""
    params = inspect.signature(fn).parameters
    accepts_kwargs = any(
        param.kind is inspect.Parameter.VAR_KEYWORD for param in params.values()
    )
    kwargs: dict[str, Any] = {}
    if accepts_kwargs or "feature_key" in params:
        kwargs["feature_key"] = feature_key
    if accepts_kwargs or "default_model" in params:
        kwargs["default_model"] = default_model
    return fn(**kwargs)


def get_effective_agent_llm_config() -> EffectiveLlmConfig:
    """Resolve the Agent-only LLM route without affecting business text models."""
    if not _uses_ce_gateway_settings():
        return invoke_effective_llm_config(get_effective_llm_config)

    settings = get_model_gateway_settings()
    agent_llm_mode = normalize_agent_llm_mode(settings.get("agent_llm_mode"))
    if agent_llm_mode != AGENT_LLM_MODE_THIRD_PARTY:
        return invoke_effective_llm_config(
            get_effective_llm_config,
            feature_key="HERMES",
        )
    return EffectiveLlmConfig(
        mode=AGENT_LLM_MODE_THIRD_PARTY,
        source=AGENT_LLM_MODE_THIRD_PARTY,
        base_url=normalize_relay_base_url(settings.get("agent_llm_base_url", "")),
        api_key=normalize_api_key(settings.get("agent_llm_api_key", "")),
        model=str(settings.get("agent_llm_model", "")).strip(),
        is_brainclaw=False,
    )


def _int_setting(value: str | None, default: int) -> int:
    try:
        return int(str(value or "").strip())
    except ValueError:
        return default


def _bool_setting(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def get_effective_media_relay_config(
    *,
    explicit_config: EffectiveMediaRelayConfig | None = None,
    env_provider: str | None = None,
    env_ttl_seconds: int | str | None = None,
    env_endpoint: str | None = None,
    env_bucket: str | None = None,
    env_access_key_id: str | None = None,
    env_access_key_secret: str | None = None,
    env_cloud_name: str | None = None,
    env_cloudinary_api_key: str | None = None,
    env_cloudinary_api_secret: str | None = None,
    env_cloudinary_folder: str | None = None,
) -> EffectiveMediaRelayConfig:
    if explicit_config is not None:
        if type(explicit_config) is not EffectiveMediaRelayConfig:
            raise TypeError("explicit_config must be an EffectiveMediaRelayConfig")
        return explicit_config
    settings = get_model_gateway_settings() if _uses_ce_gateway_settings() else {}
    db_provider = str(settings.get("media_relay_provider", "")).strip().lower()
    db_endpoint = str(settings.get("oss_relay_endpoint", "")).strip()
    db_bucket = str(settings.get("oss_relay_bucket", "")).strip()
    db_access_key_id = str(settings.get("oss_relay_ak", "")).strip()
    db_access_key_secret = str(settings.get("oss_relay_sk", "")).strip()
    db_cloud_name = str(settings.get("cloudinary_relay_cloud_name", "")).strip()
    db_cloudinary_api_key = str(settings.get("cloudinary_relay_api_key", "")).strip()
    db_cloudinary_api_secret = str(
        settings.get("cloudinary_relay_api_secret", "")
    ).strip()
    db_cloudinary_folder = (
        str(settings.get("cloudinary_relay_folder", "")).strip().strip("/")
    )
    has_db_config = any(
        [
            db_provider,
            db_endpoint,
            db_bucket,
            db_access_key_id,
            db_access_key_secret,
            db_cloud_name,
            db_cloudinary_api_key,
            db_cloudinary_api_secret,
            db_cloudinary_folder,
        ]
    )
    has_db_config = has_db_config or any(key.startswith("s3_relay_") for key in settings)
    if has_db_config:
        return EffectiveMediaRelayConfig(
            source="database",
            provider=db_provider or "aliyun_oss",
            ttl_seconds=_int_setting(settings.get("media_relay_ttl_seconds"), 1800),
            endpoint=db_endpoint,
            bucket=db_bucket,
            access_key_id=db_access_key_id,
            access_key_secret=db_access_key_secret,
            cloud_name=db_cloud_name,
            cloudinary_api_key=db_cloudinary_api_key,
            cloudinary_api_secret=db_cloudinary_api_secret,
            cloudinary_folder=db_cloudinary_folder,
            s3_endpoint=settings.get("s3_relay_endpoint", ""),
            s3_bucket=settings.get("s3_relay_bucket", ""),
            s3_access_key_id=settings.get("s3_relay_ak", ""),
            s3_access_key_secret=settings.get("s3_relay_sk", ""),
            s3_region=settings.get("s3_relay_region", "us-east-1"),
            s3_path_style=settings.get("s3_relay_path_style", "0") == "1",
        )

    raw_ttl = (
        env_ttl_seconds
        if env_ttl_seconds is not None
        else os.environ.get(
            "MEDIA_RELAY_TTL_SECONDS",
            "1800",
        )
    )
    return EffectiveMediaRelayConfig(
        source="environment",
        provider=str(
            env_provider or os.environ.get("MEDIA_RELAY_PROVIDER", "aliyun_oss")
        )
        .strip()
        .lower(),
        ttl_seconds=_int_setting(str(raw_ttl), 1800),
        endpoint=str(env_endpoint or os.environ.get("OSS_RELAY_ENDPOINT", "")).strip(),
        bucket=str(env_bucket or os.environ.get("OSS_RELAY_BUCKET", "")).strip(),
        access_key_id=str(
            env_access_key_id or os.environ.get("OSS_RELAY_AK", "")
        ).strip(),
        access_key_secret=str(
            env_access_key_secret or os.environ.get("OSS_RELAY_SK", "")
        ).strip(),
        cloud_name=str(
            env_cloud_name or os.environ.get("CLOUDINARY_RELAY_CLOUD_NAME", "")
        ).strip(),
        cloudinary_api_key=str(
            env_cloudinary_api_key or os.environ.get("CLOUDINARY_RELAY_API_KEY", "")
        ).strip(),
        cloudinary_api_secret=str(
            env_cloudinary_api_secret
            or os.environ.get("CLOUDINARY_RELAY_API_SECRET", "")
        ).strip(),
        cloudinary_folder=str(
            env_cloudinary_folder or os.environ.get("CLOUDINARY_RELAY_FOLDER", "")
        )
        .strip()
        .strip("/"),
        s3_endpoint=os.environ.get("S3_RELAY_ENDPOINT", "").strip(),
        s3_bucket=os.environ.get("S3_RELAY_BUCKET", "").strip(),
        s3_access_key_id=os.environ.get("S3_RELAY_AK", "").strip(),
        s3_access_key_secret=os.environ.get("S3_RELAY_SK", "").strip(),
        s3_region=os.environ.get("S3_RELAY_REGION", "us-east-1").strip(),
        s3_path_style=os.environ.get("S3_RELAY_PATH_STYLE", "0").strip().lower()
        in {"1", "true", "yes"},
    )


def get_effective_cognee_embedding_config(
    *,
    env_provider: str | None = None,
    env_model: str | None = None,
    env_dimensions: str | int | None = None,
    llm_provider: str | None = None,
) -> EffectiveCogneeEmbeddingConfig:
    saved: dict[str, Any] = {}
    if _uses_ce_gateway_settings():
        gateway = get_effective_newapi_config()
        if gateway.mode == MODE_CUSTOM:
            saved = get_newapi_embedding_model_config()
    if saved:
        saved_batch_size = str(
            saved.get("batchSize")
            or os.environ.get("EMBEDDING_BATCH_SIZE", DEFAULT_EMBEDDING_BATCH_SIZE)
        ).strip()
        if saved_batch_size:
            saved_batch_size = str(_int_setting(saved_batch_size, 0) or "")
        direct_base_url = ""
        direct_api_key = ""
        direct_channel_id = str(saved.get("channelId") or "").strip().lower()
        resolved_upstream_provider = str(saved["provider"])
        resolved_model = str(saved["internalModel"])
        if is_direct_multi_channel_mode():
            ch_base, ch_key, ch_id, ch_provider = resolve_channel_credentials(
                channel_id=direct_channel_id,
                provider=str(saved["provider"]),
            )
            if ch_base and ch_key:
                direct_base_url = ch_base
                direct_api_key = ch_key
                direct_channel_id = ch_id
                if ch_provider:
                    resolved_upstream_provider = ch_provider
                resolved_model = str(saved["upstreamModel"])
        return EffectiveCogneeEmbeddingConfig(
            source="database",
            provider="newapi",
            model=resolved_model,
            dimensions=str(saved["dimension"]),
            upstream_provider=resolved_upstream_provider,
            upstream_model=str(saved["upstreamModel"]),
            batch_size=saved_batch_size or DEFAULT_EMBEDDING_BATCH_SIZE,
            base_url=direct_base_url,
            api_key=direct_api_key,
            channel_id=direct_channel_id,
        )

    # Product runtime always sends embeddings through newAPI. Keep the
    # arguments for API compatibility, but do not let legacy provider settings
    # bypass the gateway.
    del env_provider, llm_provider
    provider = DEFAULT_COGNEE_EMBEDDING_PROVIDER
    default_model = DEFAULT_COGNEE_EMBEDDING_MODEL
    model = str(
        env_model or os.environ.get("COGNEE_EMBEDDING_MODEL", default_model)
    ).strip()
    dimensions = (
        str(
            env_dimensions
            if env_dimensions is not None
            else os.environ.get("COGNEE_EMBEDDING_DIM", DEFAULT_COGNEE_EMBEDDING_DIM)
        ).strip()
        or DEFAULT_COGNEE_EMBEDDING_DIM
    )
    batch_size = str(
        os.environ.get("EMBEDDING_BATCH_SIZE", DEFAULT_EMBEDDING_BATCH_SIZE)
    ).strip()
    if batch_size:
        batch_size = str(_int_setting(batch_size, 0) or "")
    if not batch_size:
        batch_size = DEFAULT_EMBEDDING_BATCH_SIZE
    return EffectiveCogneeEmbeddingConfig(
        source="environment",
        provider=provider,
        model=model,
        dimensions=dimensions,
        upstream_provider="",
        upstream_model="",
        batch_size=batch_size,
    )


def build_model_gateway_status(
    *,
    official_base_url: str | None = None,
    official_api_key: str | None = None,
) -> dict[str, Any]:
    uses_ce_settings = _uses_ce_gateway_settings()
    settings = get_model_gateway_settings() if uses_ce_settings else {}
    # CE reads the official relay from its own settings database; there is
    # no pre-filled default. EE reads the environment. An unconfigured
    # install reports baseUrl "" and configured False.
    env_official_base_url = normalize_relay_base_url(
        ""
        if uses_ce_settings
        else (
            os.environ.get("NEWAPI_BASE_URL", "") or official_base_url or ""
        )
    )
    official_base_url_value = (
        normalize_relay_base_url(settings.get("official_newapi_base_url", ""))
        if uses_ce_settings
        else env_official_base_url
    )
    env_official_api_key = (
        ""
        if uses_ce_settings
        else normalize_api_key(
            official_api_key
            if official_api_key is not None
            else os.environ.get("NEWAPI_API_KEY", "")
        )
    )
    db_official_api_key = (
        normalize_api_key(settings.get("official_newapi_api_key", ""))
        if uses_ce_settings
        else ""
    )
    official_api_key_value = (
        db_official_api_key if uses_ce_settings else env_official_api_key
    )
    custom_base_url = (
        normalize_relay_base_url(settings.get("custom_newapi_base_url", ""))
        if uses_ce_settings
        else ""
    )
    custom_api_key = (
        normalize_api_key(settings.get("custom_newapi_api_key", ""))
        if uses_ce_settings
        else ""
    )
    effective = get_effective_newapi_config(
        official_base_url=official_base_url,
        official_api_key=official_api_key,
    )
    effective_llm = get_effective_llm_config()
    agent_llm_mode = normalize_agent_llm_mode(settings.get("agent_llm_mode"))
    agent_llm_base_url = normalize_relay_base_url(
        settings.get("agent_llm_base_url", "")
    )
    agent_llm_api_key = normalize_api_key(settings.get("agent_llm_api_key", ""))
    agent_llm_model = str(settings.get("agent_llm_model", "")).strip()
    custom_llm_mode = normalize_custom_llm_mode(settings.get("custom_llm_mode"))
    brainclaw_base_url = normalize_relay_base_url(
        settings.get("brainclaw_newapi_base_url", "")
    )
    # Same rule as the effective config: the official key is only shown as the
    # BrainClaw key when the endpoint is the official one.
    dedicated_brainclaw_key = normalize_api_key(
        settings.get("brainclaw_newapi_api_key", "")
    )
    brainclaw_api_key = dedicated_brainclaw_key or (
        official_api_key_value
        if _is_official_relay_url(brainclaw_base_url, official_base_url_value)
        else ""
    )
    return {
        "mode": effective.mode,
        "effective": {
            "source": effective.source,
            "baseUrl": effective.base_url,
            "apiKeyPreview": mask_secret(effective.api_key),
            "configured": bool(effective.base_url and effective.api_key),
        },
        "llmEffective": {
            "mode": effective_llm.mode,
            "source": effective_llm.source,
            "baseUrl": effective_llm.base_url,
            "apiKeyPreview": mask_secret(effective_llm.api_key),
            "configured": (
                bool(
                    effective_llm.base_url
                    and effective_llm.api_key
                    and effective_llm.model
                )
                if effective_llm.source == "custom_direct"
                else bool(effective_llm.base_url and effective_llm.api_key)
            ),
            "model": effective_llm.model,
            "brainclaw": effective_llm.is_brainclaw,
        },
        "agent": {
            "mode": agent_llm_mode,
            "baseUrl": agent_llm_base_url,
            "apiKeyPreview": mask_secret(agent_llm_api_key),
            "model": agent_llm_model,
            "configured": bool(
                agent_llm_base_url and agent_llm_api_key and agent_llm_model
            ),
        },
        "official": {
            "baseUrl": official_base_url_value,
            "apiKeyPreview": mask_secret(official_api_key_value),
            "configured": bool(official_base_url_value and official_api_key_value),
            "source": "database" if uses_ce_settings else "environment",
            "environment": {
                "baseUrl": env_official_base_url,
                "apiKeyPreview": mask_secret(env_official_api_key),
                "configured": bool(env_official_base_url and env_official_api_key),
            },
        },
        "brainclaw": {
            "baseUrl": brainclaw_base_url,
            "apiKeyPreview": mask_secret(brainclaw_api_key),
            # Distinct from apiKeyPreview, which is non-empty even when it is
            # only the official key showing through. A caller asking "is a
            # BrainClaw key configured?" must read this: the preview answers a
            # different question and treating it as this one is what allowed a
            # custom endpoint to be saved with no dedicated key at all.
            "dedicatedKeyConfigured": bool(dedicated_brainclaw_key),
            "configured": bool(brainclaw_base_url and brainclaw_api_key),
        },
        "custom": {
            "llmMode": custom_llm_mode,
            "baseUrl": custom_base_url,
            "apiKeyPreview": mask_secret(custom_api_key),
            "configured": bool(
                (custom_base_url and custom_api_key)
                or (
                    uses_ce_settings
                    and is_direct_multi_channel_mode(settings)
                    and effective.base_url
                    and effective.api_key
                )
            ),
            "adminBaseUrl": settings.get("custom_newapi_admin_base_url", ""),
            "tokenName": settings.get("custom_newapi_token_name", ""),
            "tokenId": settings.get("custom_newapi_token_id", ""),
            "directMultiChannel": (
                is_direct_multi_channel_mode(settings) if uses_ce_settings else False
            ),
            "featureModels": (
                build_feature_model_mappings_status() if uses_ce_settings else {}
            ),
            "mediaModelsReplaceCatalog": (
                is_media_models_catalog_replaced() if uses_ce_settings else False
            ),
        },
        "reasoning": get_llm_reasoning_settings(),
    }


def build_newapi_database_status(
    *,
    sql_dsn: str | None = None,
    sqlite_path: str | None = None,
    admin_username: str | None = None,
) -> dict[str, Any]:
    settings = get_model_gateway_settings()
    db_sql_dsn = str(settings.get("custom_newapi_db_sql_dsn", "")).strip()
    db_sqlite_path = str(settings.get("custom_newapi_db_sqlite_path", "")).strip()
    db_admin_username = str(settings.get("custom_newapi_admin_username", "")).strip()
    env_sql_dsn = str(
        sql_dsn if sql_dsn is not None else os.environ.get("NEWAPI_SQL_DSN", "")
    )
    env_sql_dsn = env_sql_dsn.strip()
    env_sqlite_path = str(
        sqlite_path
        if sqlite_path is not None
        else os.environ.get("NEWAPI_SQLITE_PATH", "")
    ).strip()
    if not db_sql_dsn and not env_sql_dsn:
        from novelvideo.config import STATE_DIR

        env_sql_dsn = "local"
        env_sqlite_path = env_sqlite_path or str(
            Path(STATE_DIR) / "newapi" / "one-api.db"
        )
    effective_sql_dsn = db_sql_dsn or env_sql_dsn
    effective_sqlite_path = db_sqlite_path or env_sqlite_path
    source = (
        "database"
        if any([db_sql_dsn, db_sqlite_path, db_admin_username])
        else "environment"
    )
    configured = bool(
        effective_sql_dsn and (effective_sql_dsn != "local" or effective_sqlite_path)
    )
    available = configured
    if effective_sql_dsn == "local":
        available = bool(
            effective_sqlite_path and Path(effective_sqlite_path).expanduser().is_file()
        )
    return {
        "configured": configured,
        "available": available,
        "source": source,
        "databaseType": "sqlite" if effective_sql_dsn == "local" else "external",
    }


def build_media_relay_status(
    *,
    env_provider: str | None = None,
    env_ttl_seconds: int | str | None = None,
    env_endpoint: str | None = None,
    env_bucket: str | None = None,
    env_access_key_id: str | None = None,
    env_access_key_secret: str | None = None,
    env_cloud_name: str | None = None,
    env_cloudinary_api_key: str | None = None,
    env_cloudinary_api_secret: str | None = None,
    env_cloudinary_folder: str | None = None,
) -> dict[str, Any]:
    effective = get_effective_media_relay_config(
        env_provider=env_provider,
        env_ttl_seconds=env_ttl_seconds,
        env_endpoint=env_endpoint,
        env_bucket=env_bucket,
        env_access_key_id=env_access_key_id,
        env_access_key_secret=env_access_key_secret,
        env_cloud_name=env_cloud_name,
        env_cloudinary_api_key=env_cloudinary_api_key,
        env_cloudinary_api_secret=env_cloudinary_api_secret,
        env_cloudinary_folder=env_cloudinary_folder,
    )
    aliyun_configured = bool(
        effective.endpoint
        and effective.bucket
        and effective.access_key_id
        and effective.access_key_secret
    )
    cloudinary_configured = bool(
        effective.cloud_name
        and effective.cloudinary_api_key
        and effective.cloudinary_api_secret
    )
    s3_configured = bool(
        effective.s3_endpoint
        and effective.s3_bucket
        and effective.s3_region
        and effective.s3_access_key_id
        and effective.s3_access_key_secret
    )
    return {
        "source": effective.source,
        "provider": effective.provider,
        "ttlSeconds": effective.ttl_seconds,
        "endpoint": effective.endpoint,
        "bucket": effective.bucket,
        "accessKeyIdPreview": mask_secret(effective.access_key_id),
        "accessKeySecretPreview": mask_secret(effective.access_key_secret),
        "cloudName": effective.cloud_name,
        "cloudinaryApiKeyPreview": mask_secret(effective.cloudinary_api_key),
        "cloudinaryApiSecretPreview": mask_secret(effective.cloudinary_api_secret),
        "apiFolder": effective.cloudinary_folder,
        "s3Endpoint": effective.s3_endpoint,
        "s3Bucket": effective.s3_bucket,
        "s3Region": effective.s3_region,
        "s3PathStyle": effective.s3_path_style,
        "s3AccessKeyIdPreview": mask_secret(effective.s3_access_key_id),
        "s3AccessKeySecretPreview": mask_secret(effective.s3_access_key_secret),
        "configured": (
            cloudinary_configured
            if effective.provider == "cloudinary"
            else s3_configured
            if effective.provider == "s3"
            else aliyun_configured
        ),
    }
