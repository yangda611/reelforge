"""NovelVideo 配置模块。

独立的配置系统，不依赖 SuperScript。
"""

import inspect
import os
from contextvars import ContextVar
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from novelvideo.official_defaults import (
    DEFAULT_TEXT_MODEL_BY_ENV,
    # Kept as an (empty) placeholder: no relay is configured by default.
    # Route callers still pass it as the official base URL; the gateway
    # settings resolve the operator-configured URL from settings.db instead.
    OFFICIAL_NEWAPI_BASE_URL,
)
from novelvideo.shared.runtime_env import is_ce_effective, uses_local_ce_runtime

# 加载环境变量（必须在任何其他导入之前）
load_dotenv()

# =============================================================================
# 模型提供商配置
# =============================================================================

PROVIDER_PRESETS = {
    "openai": {
        "base_url": None,
        "default_model": "gpt-4o",
        "timeout": 120,
        "api_key_env": "OPENAI_API_KEY",
    },
    "anthropic": {
        "base_url": None,
        "default_model": "claude-sonnet-4-5",
        "timeout": 120,
        "api_key_env": "ANTHROPIC_API_KEY",
    },
    "gemini": {
        "base_url": None,
        "default_model": "gemini-3.5-flash",
        "timeout": 300,
        "api_key_env": "GOOGLE_API_KEY",
    },
    "openrouter": {
        "base_url": "https://openrouter.ai/api/v1",
        "default_model": "gemini-3.5-flash",
        "timeout": 300,
        "api_key_env": "OPENROUTER_API_KEY",
    },
    "volcengine": {
        "base_url": "https://ark.cn-beijing.volces.com/api/v3",
        "default_model": "doubao-seed-1-6-251015",
        "timeout": 1800,
        "api_key_env": "ARK_API_KEY",
    },
}

PROVIDER_ALIASES = {
    "doubao": "volcengine",
    "ark": "volcengine",
    "claude": "anthropic",
    "gpt": "openai",
    "google": "gemini",
    "or": "openrouter",
}


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    normalized = raw.strip().lower()
    if normalized in {"1", "true", "yes", "y", "on"}:
        return True
    if normalized in {"0", "false", "no", "n", "off"}:
        return False
    return default


def get_pydantic_model(
    provider_override: str | None = None,
    model_name_override: str | None = None,
    *,
    brainclaw_profile=None,
    model_env: str = "MODEL_NAME",
):
    """Return a PydanticAI model routed through the effective NewAPI gateway.

    This is the compatibility factory used by older Agent call sites. Provider
    settings still select their legacy default model when no model name is
    supplied in legacy/EE mode, while CE direct multi-channel mode resolves the
    user's configured channel/model without injecting a legacy provider default.

    Args:
        provider_override: Select the legacy provider preset used for a default
            model name. The request transport remains NewAPI.
        model_name_override: Override the model name sent to NewAPI.
        model_env: Optional logical feature key / env name used in direct mode.
    """
    provider = (
        provider_override or os.environ.get("MODEL_PROVIDER", "volcengine")
    ).lower()
    provider = PROVIDER_ALIASES.get(provider, provider)

    if provider not in PROVIDER_PRESETS:
        available = list(PROVIDER_PRESETS.keys()) + list(PROVIDER_ALIASES.keys())
        raise ValueError(
            f"Unknown provider: {provider}. Available: {', '.join(available)}"
        )

    preset = PROVIDER_PRESETS[provider]
    explicit_model = (
        str(model_name_override).strip()
        if model_name_override is not None and str(model_name_override).strip()
        else _clean_env_value("MODEL_NAME")
    )

    if (
        provider == "openrouter"
        and explicit_model
        and explicit_model.startswith("openrouter/")
    ):
        explicit_model = explicit_model[len("openrouter/") :]

    target_env = (model_env or "").strip() or "MODEL_NAME"
    return get_newapi_text_pydantic_model(
        target_env,
        preset["default_model"],
        model_name_override=explicit_model,
        brainclaw_profile=brainclaw_profile,
        capability="text.generate.agent",
        timeout_seconds_override=_env_float(
            "MODEL_TIMEOUT",
            float(preset.get("timeout", 120)),
        ),
    )


def _clean_env_value(name: str | None) -> str | None:
    if not name:
        return None
    value = os.environ.get(name)
    if value is None:
        return None
    value = value.strip()
    return value or None


def get_newapi_text_model_name(model_env: str, default_model: str) -> str:
    """Return the logical newAPI text model for a path-specific task."""
    return _clean_env_value(model_env) or DEFAULT_TEXT_MODEL_BY_ENV.get(
        model_env, default_model
    )


def _call_effective_llm_config(
    fn: Any,
    *,
    feature_key: str | None,
    default_model: str | None,
) -> Any:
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


def _resolve_text_gateway_route(
    model_env: str,
    default_model: str | None = None,
    *,
    model_name_override: str | None = None,
):
    from novelvideo.model_gateway_settings import (
        _DC_DEFAULT_MODEL_TO_FEATURE_ID,
        EffectiveLlmConfig,
        get_effective_llm_config,
        resolve_direct_media_gateway_target,
    )
    from novelvideo.official_defaults import ADVANCED_TEXT_MODEL_BY_ENV

    explicit_model = str(model_name_override or "").strip()
    env_model = _clean_env_value(model_env)
    if not uses_local_ce_runtime():
        selected = explicit_model or env_model or default_model
        if selected:
            return get_effective_llm_config(), selected
        raise ValueError(f"Missing required EE model route: {model_env}")

    is_dc_alias = bool(
        explicit_model
        and (
            explicit_model.lower() in _DC_DEFAULT_MODEL_TO_FEATURE_ID
            or explicit_model.startswith("DC-")
        )
    )
    direct_blockout = (
        resolve_direct_media_gateway_target(explicit_model, "blockout")
        if explicit_model
        else None
    )
    if direct_blockout is not None and direct_blockout.base_url and direct_blockout.api_key:
        direct_llm = EffectiveLlmConfig(
            mode="advanced",
            source="custom_direct",
            base_url=direct_blockout.base_url,
            api_key=direct_blockout.api_key,
            model=direct_blockout.upstream_model,
            is_brainclaw=False,
            provider=direct_blockout.provider,
            channel_id=direct_blockout.channel_id,
            proxy_mode=direct_blockout.proxy_mode,
        )
        return direct_llm, direct_blockout.upstream_model

    lookup_feature = explicit_model if is_dc_alias else model_env
    llm_config = _call_effective_llm_config(
        get_effective_llm_config,
        feature_key=lookup_feature,
        default_model=default_model or explicit_model,
    )
    if getattr(llm_config, "is_brainclaw", False):
        return llm_config, "brainclaw"
    if getattr(llm_config, "source", "") == "custom_direct":
        if not getattr(llm_config, "base_url", "") or not getattr(
            llm_config, "api_key", ""
        ):
            feature_label = lookup_feature or model_env
            raise ValueError(
                f"Direct LLM gateway is not configured for {feature_label}. "
                "Please configure a provider channel API Key or Agent LLM in Settings."
            )
        if explicit_model and not is_dc_alias:
            return llm_config, explicit_model
        llm_model = str(getattr(llm_config, "model", "") or "").strip()
        if llm_model:
            return llm_config, llm_model
        feature_label = lookup_feature or model_env
        raise ValueError(
            f"Direct LLM model is not configured for {feature_label}. "
            "Please configure a model under Settings -> Feature Models or Agent LLM."
        )
    # Official channel pointed at a third-party gateway: use the text model
    # resolved (and saved) for that gateway. The DC-* aliases below only
    # exist on a self-hosted NewAPI with those mappings, so falling through
    # to them here would fail with model_not_found on the third-party
    # gateway. A per-call override still wins; a task env var does not,
    # because it usually holds a DC-* alias that does not exist on this
    # gateway. In Custom/Advanced mode llm_config.model is empty, so the
    # env var and the DC-* alias keep working exactly as before.
    if explicit_model:
        return llm_config, explicit_model
    llm_model = getattr(llm_config, "model", "")
    if llm_model:
        return llm_config, llm_model
    selected = env_model or ADVANCED_TEXT_MODEL_BY_ENV.get(model_env)
    if selected:
        return llm_config, selected
    if default_model:
        return llm_config, default_model
    raise ValueError(f"Missing required CE Advanced model route: {model_env}")


def get_effective_newapi_text_model_name(
    model_env: str,
    default_model: str | None = None,
    *,
    model_name_override: str | None = None,
) -> str:
    """Resolve one text route without silently falling back across editions."""
    _llm_config, model_name = _resolve_text_gateway_route(
        model_env,
        default_model,
        model_name_override=model_name_override,
    )
    return model_name


_OPENAI_NATIVE_MODEL_PREFIXES = (
    "gpt-",
    "chatgpt-",
    "o1-",
    "o3-",
    "o4-",
)
_OPENAI_NATIVE_EXACT_NAMES = frozenset({"o1", "o3", "o4"})
_PROFILE_OVERRIDE: ContextVar[Any] = ContextVar(
    "novelvideo_openai_profile_override",
    default=None,
)


def _split_model_vendor_prefix(model_name: str) -> tuple[str, str]:
    raw = (model_name or "").strip()
    if "/" not in raw:
        return "", raw
    vendor, _, bare = raw.partition("/")
    return vendor.strip().lower(), bare.strip()


def _is_openai_native_text_model(model_name: str, *, provider: str = "") -> bool:
    vendor, bare = _split_model_vendor_prefix(model_name)
    lower = bare.lower()
    if not lower:
        return False
    # Opaque NewAPI aliases and BrainClaw preserve standard OpenAI wire behavior
    # by default; if an alias maps to a stricter model, 400 fallback adapts.
    if lower == "brainclaw" or bare.startswith("DC-"):
        return True
    if vendor == "openai":
        return True
    if vendor and vendor != "openai":
        return False
    clean_provider = (provider or "").strip().lower()
    if clean_provider and clean_provider not in {"openai", "azure", "openrouter", "custom"}:
        return False
    return lower in _OPENAI_NATIVE_EXACT_NAMES or lower.startswith(
        _OPENAI_NATIVE_MODEL_PREFIXES
    )


def _get_newapi_text_model_profile(model_name: str, *, provider: str = ""):
    """Return an OpenAI-compatible model profile tailored for the target model."""
    vendor, bare = _split_model_vendor_prefix(model_name)
    lower = bare.lower()
    if not lower:
        return None
    if lower.startswith("gemini-") and vendor in {"", "google"}:
        if "image" in lower:
            return None
        from pydantic_ai.providers.openrouter import OpenRouterProvider

        return OpenRouterProvider.model_profile(f"google/{bare}")
    if _is_openai_native_text_model(model_name, provider=provider):
        return None

    # Non-OpenAI / non-Gemini models (Claude, DeepSeek, Qwen, GLM, Kimi, etc.)
    # often reject tool_choice="required" or strict tool schemas on relays,
    # especially when reasoning/thinking is active. Fall back to tool_choice="auto".
    from pydantic_ai.profiles.openai import OpenAIModelProfile, openai_model_profile

    base_profile = OpenAIModelProfile.from_profile(openai_model_profile(bare))
    return replace(
        base_profile,
        openai_supports_tool_choice_required=False,
        openai_supports_strict_tool_definition=False,
    )


def _newapi_text_http_client_factory(
    *,
    timeout_seconds: float,
    proxy_mode: str | None = None,
) -> Any:
    from novelvideo.shared.http_client import build_httpx_async_client

    def factory():
        from novelvideo.brainclaw_control_context_transport import (
            sign_brainclaw_control_context,
        )
        from novelvideo.brainclaw_outcome_runtime import capture_brainclaw_receipt

        return build_httpx_async_client(
            timeout=timeout_seconds,
            proxy_mode=proxy_mode,
            env_var="NEWAPI_TEXT_TRUST_ENV",
            # The request hook signs the serialised body; it is the last point
            # where the exact bytes BrainClaw will digest are still visible.
            event_hooks={
                "request": [sign_brainclaw_control_context],
                "response": [capture_brainclaw_receipt],
            },
        )

    return factory


def _newapi_text_openai_provider(
    *,
    api_key: str,
    base_url: str,
    timeout_seconds: float,
    default_headers: dict[str, str] | None = None,
    proxy_mode: str | None = None,
):
    from openai import AsyncOpenAI
    from pydantic_ai.providers.openai import OpenAIProvider

    class _LifecycleManagedOpenAIProvider(OpenAIProvider):
        def __init__(self) -> None:
            if proxy_mode and proxy_mode != "inherit":
                http_client_factory = _newapi_text_http_client_factory(
                    timeout_seconds=timeout_seconds,
                    proxy_mode=proxy_mode,
                )
            else:
                http_client_factory = _newapi_text_http_client_factory(
                    timeout_seconds=timeout_seconds,
                )
            http_client = http_client_factory()
            super().__init__(
                openai_client=AsyncOpenAI(
                    api_key=api_key,
                    base_url=base_url,
                    timeout=timeout_seconds,
                    max_retries=0,
                    http_client=http_client,
                    default_headers=default_headers,
                ),
            )
            self._own_http_client = http_client
            self._http_client_factory = http_client_factory

    return _LifecycleManagedOpenAIProvider()


def _apply_configured_reasoning_effort(
    model_settings: Any,
    *,
    model_env: str | None = None,
    is_managed_brainclaw: bool = False,
) -> Any:
    """Apply configured thinking level to outgoing NewAPI text/vision requests."""
    from novelvideo.model_gateway_settings import (
        REASONING_EFFORT_OFF,
        get_effective_reasoning_effort,
        get_explicit_llm_reasoning_effort,
    )

    if model_settings is not None and not isinstance(model_settings, dict):
        return model_settings

    explicit = get_explicit_llm_reasoning_effort(model_env)
    if explicit is not None:
        updated = dict(model_settings or {})
        if explicit == REASONING_EFFORT_OFF:
            updated.pop("openai_reasoning_effort", None)
            if model_settings is None and not updated:
                return None
            return updated
        updated["openai_reasoning_effort"] = explicit
        return updated

    if isinstance(model_settings, dict) and "openai_reasoning_effort" in model_settings:
        return model_settings

    if is_managed_brainclaw:
        return model_settings

    effort = get_effective_reasoning_effort(model_env)
    if not effort:
        return model_settings
    updated = dict(model_settings or {})
    updated["openai_reasoning_effort"] = effort
    return updated


def _newapi_text_openai_model(
    model_name: str,
    *,
    api_key: str,
    base_url: str,
    timeout_seconds: float,
    profile: Any,
    default_headers: dict[str, str] | None = None,
    model_env: str | None = None,
    proxy_mode: str | None = None,
):
    from contextlib import asynccontextmanager

    from pydantic_ai.models import Model
    from pydantic_ai.models.openai import OpenAIChatModel
    from novelvideo.utils.model_context_budget import TextContextBudget

    context_budget = TextContextBudget.from_env()
    is_managed_brainclaw = model_name == "brainclaw" and bool(
        default_headers and "X-BrainClaw-Profile" in default_headers
    )

    class _AutoClosingOpenAIChatModel(OpenAIChatModel):
        @property
        def profile(self):
            override = _PROFILE_OVERRIDE.get()
            if override is not None:
                return override
            cached = getattr(self, "_base_profile_cache", None)
            if cached is None:
                cached = Model.profile.func(self)
                self._base_profile_cache = cached
            return cached

        @profile.setter
        def profile(self, value: Any) -> None:
            self._base_profile_cache = value

        @staticmethod
        def _next_compat_relaxation(
            exc: BaseException,
            *,
            settings: dict[str, Any] | None,
            current_profile: Any,
            parameters: Any,
        ) -> tuple[dict[str, Any] | None, Any] | None:
            from pydantic_ai.exceptions import ModelHTTPError
            from pydantic_ai.profiles.openai import OpenAIModelProfile

            from novelvideo.model_gateway_runtime import current_model_gateway_context

            # Only downgrade request parameters on definite no-cost 400/422 rejections,
            # and never issue extra HTTP attempts inside an organization egress claim.
            if not isinstance(exc, ModelHTTPError) or exc.status_code not in {400, 422}:
                return None
            ctx = current_model_gateway_context()
            if ctx is not None and ctx.is_organization:
                return None

            openai_profile = OpenAIModelProfile.from_profile(current_profile)
            has_tools = bool(
                getattr(parameters, "function_tools", None)
                or getattr(parameters, "output_tools", None)
            )
            can_relax_tool_forcing = (
                openai_profile.openai_supports_tool_choice_required and has_tools
            )
            can_drop_reasoning = isinstance(settings, dict) and bool(
                settings.get("openai_reasoning_effort")
            )
            can_drop_json_object = (
                getattr(parameters, "output_mode", None) == "prompted"
                and openai_profile.supports_json_object_output
            )

            body_text = str(getattr(exc, "body", None) or exc).lower()
            mentions_reasoning = any(
                tok in body_text for tok in ("reasoning", "thinking", "effort")
            )
            mentions_tool = any(tok in body_text for tok in ("tool_choice", "tool"))
            mentions_response_format = (
                "response_format" in body_text or "json_object" in body_text
            )

            if can_drop_json_object and mentions_response_format:
                return settings, replace(openai_profile, supports_json_object_output=False)
            if can_drop_reasoning and mentions_reasoning and not mentions_tool:
                next_settings = {
                    k: v for k, v in settings.items() if k != "openai_reasoning_effort"
                }
                return next_settings, current_profile
            if can_relax_tool_forcing:
                return settings, replace(
                    openai_profile,
                    openai_supports_tool_choice_required=False,
                    openai_supports_strict_tool_definition=False,
                )
            if can_drop_reasoning:
                next_settings = {
                    k: v for k, v in settings.items() if k != "openai_reasoning_effort"
                }
                return next_settings, current_profile
            if can_drop_json_object:
                return settings, replace(openai_profile, supports_json_object_output=False)
            return None

        async def _checked_settings(self, messages, settings, parameters):
            if context_budget is None:
                return settings
            prepared_settings, prepared_parameters = self.prepare_request(
                settings, parameters
            )
            payload = {
                "messages": await self._map_messages(
                    messages, prepared_parameters, model_settings=prepared_settings
                ),
                "tools": [
                    self._map_tool_definition(tool, prepared_settings or {})
                    for tool in [
                        *prepared_parameters.function_tools,
                        *prepared_parameters.output_tools,
                    ]
                ],
            }
            if prepared_parameters.output_object is not None:
                payload["response_format"] = self._map_json_schema(
                    prepared_parameters.output_object
                )
            if prepared_settings and prepared_settings.get("extra_body"):
                payload["extra_body"] = prepared_settings["extra_body"]
            checked = context_budget.checked_settings(payload, prepared_settings)
            # Preparation can move options such as thinking into request
            # parameters. Let the real request prepare the original options,
            # carrying forward only our explicit output reservation.
            return {**(settings or {}), "max_tokens": checked["max_tokens"]}

        async def _prepare_checked_settings(
            self, messages, model_settings, model_request_parameters
        ):
            effective_settings = _apply_configured_reasoning_effort(
                model_settings,
                model_env=model_env,
                is_managed_brainclaw=is_managed_brainclaw,
            )
            return await self._checked_settings(
                messages, effective_settings, model_request_parameters
            )

        async def request(
            self, messages, model_settings, model_request_parameters
        ) -> Any:
            from novelvideo.brainclaw_outcome_runtime import (
                begin_request_outcomes,
                report_request_outcomes,
                reset_request_outcomes,
            )

            token = begin_request_outcomes()
            try:
                async with self:
                    cur_settings = await self._prepare_checked_settings(
                        messages, model_settings, model_request_parameters
                    )
                    cur_profile: Any = None
                    while True:
                        active_profile = (
                            cur_profile if cur_profile is not None else self.profile
                        )
                        profile_token = _PROFILE_OVERRIDE.set(cur_profile)
                        try:
                            result = await super().request(
                                messages, cur_settings, model_request_parameters
                            )
                            break
                        except BaseException as exc:
                            nxt = self._next_compat_relaxation(
                                exc,
                                settings=cur_settings,
                                current_profile=active_profile,
                                parameters=model_request_parameters,
                            )
                            if nxt is None:
                                raise
                            cur_settings, cur_profile = nxt
                        finally:
                            _PROFILE_OVERRIDE.reset(profile_token)
                report_request_outcomes(passed=True)
                return result
            except BaseException:
                report_request_outcomes(passed=False)
                raise
            finally:
                reset_request_outcomes(token)

        @asynccontextmanager
        async def request_stream(
            self,
            messages,
            model_settings,
            model_request_parameters,
            *args: Any,
            **kwargs: Any,
        ):
            from novelvideo.brainclaw_outcome_runtime import (
                begin_request_outcomes,
                report_request_outcomes,
                reset_request_outcomes,
            )

            token = begin_request_outcomes()
            try:
                async with self:
                    cur_settings = await self._prepare_checked_settings(
                        messages, model_settings, model_request_parameters
                    )
                    cur_profile: Any = None
                    yielded = False
                    while True:
                        active_profile = (
                            cur_profile if cur_profile is not None else self.profile
                        )
                        profile_token = _PROFILE_OVERRIDE.set(cur_profile)
                        try:
                            async with super().request_stream(
                                messages,
                                cur_settings,
                                model_request_parameters,
                                *args,
                                **kwargs,
                            ) as response:
                                yielded = True
                                yield response
                                break
                        except BaseException as exc:
                            if yielded:
                                raise
                            nxt = self._next_compat_relaxation(
                                exc,
                                settings=cur_settings,
                                current_profile=active_profile,
                                parameters=model_request_parameters,
                            )
                            if nxt is None:
                                raise
                            cur_settings, cur_profile = nxt
                        finally:
                            _PROFILE_OVERRIDE.reset(profile_token)
                report_request_outcomes(passed=True)
            except BaseException:
                report_request_outcomes(passed=False)
                raise
            finally:
                reset_request_outcomes(token)

    return _AutoClosingOpenAIChatModel(
        model_name,
        provider=_newapi_text_openai_provider(
            api_key=api_key,
            base_url=base_url,
            timeout_seconds=timeout_seconds,
            default_headers=default_headers,
            proxy_mode=proxy_mode,
        ),
        profile=profile,
    )


def get_newapi_text_pydantic_model(
    model_env: str,
    default_model: str | None = None,
    *,
    model_name_override: str | None = None,
    timeout_seconds_override: float | None = None,
    brainclaw_profile=None,
    brainclaw_profile_variant=None,
    capability: str = "text.generate",
):
    """Create a PydanticAI OpenAI-compatible model that routes through newAPI."""
    from novelvideo.brainclaw_contract import brainclaw_profile_headers

    llm_config, model_name = _resolve_text_gateway_route(
        model_env,
        default_model,
        model_name_override=model_name_override,
    )
    timeout_seconds = (
        float(timeout_seconds_override)
        if timeout_seconds_override is not None
        else _env_float(
            f"{model_env}_TIMEOUT_SECONDS",
            _env_float("NEWAPI_TEXT_TIMEOUT_SECONDS", 300.0),
        )
    )
    profile = _get_newapi_text_model_profile(
        model_name, provider=getattr(llm_config, "provider", "")
    )
    # CE resolves its own route from the settings database, so it knows when
    # Advanced mode should stay clean. EE only hands a logical alias to NewAPI
    # and cannot know which upstream NewAPI maps it to, so it always declares
    # the Profile and lets NewAPI/BrainClaw decide whether to act on it.
    default_headers = brainclaw_profile_headers(
        brainclaw_profile,
        profile_variant=brainclaw_profile_variant,
        brainclaw_active=llm_config.is_brainclaw if uses_local_ce_runtime() else True,
    )
    if not uses_local_ce_runtime():
        from novelvideo.model_gateway_runtime import (
            create_request_scoped_gateway_model,
        )

        return create_request_scoped_gateway_model(
            model_name=model_name,
            capability=capability,
            timeout_seconds=timeout_seconds,
            profile=profile,
            default_headers=default_headers,
            delegate_factory=_newapi_text_openai_model,
            platform_credential_factory=lambda: get_newapi_runtime_credentials(
                api_key_override=llm_config.api_key,
                base_url_override=llm_config.base_url,
                env_api_key="MODEL_API_KEY",
                env_base_url="MODEL_BASE_URL",
            ),
        )

    api_key, base_url = get_newapi_runtime_credentials(
        api_key_override=llm_config.api_key,
        base_url_override=llm_config.base_url,
        env_api_key="MODEL_API_KEY",
        env_base_url="MODEL_BASE_URL",
    )
    if not api_key:
        raise ValueError("API key not set. Configure ReelForge API credentials.")
    return _newapi_text_openai_model(
        model_name,
        api_key=api_key,
        base_url=base_url,
        timeout_seconds=timeout_seconds,
        profile=profile,
        default_headers=default_headers,
        model_env=model_env,
        proxy_mode=getattr(llm_config, "proxy_mode", None),
    )


def get_newapi_structured_output_model_settings(
    model_env: str | None = None,
) -> dict[str, str]:
    """Return configured reasoning settings for PydanticAI structured output requests.

    DramaClaw sends opaque ``DC-*`` aliases through an OpenAI-compatible
    NewAPI endpoint.  Uses the user's configured thinking level (default
    ``high``) via ``openai_reasoning_effort``, or omits it when set to ``off``.
    """
    from novelvideo.model_gateway_settings import get_effective_reasoning_effort

    effort = get_effective_reasoning_effort(model_env)
    if not effort:
        return {}
    return {"openai_reasoning_effort": effort}


def get_newapi_structured_output_litellm_kwargs(
    model_env: str | None = "COGNEE",
) -> dict[str, Any]:
    """Return configured reasoning kwargs for Cognee/Instructor calls via LiteLLM."""
    from novelvideo.model_gateway_settings import get_effective_reasoning_effort

    effort = get_effective_reasoning_effort(model_env)
    if not effort:
        return {}
    return {
        "reasoning_effort": effort,
        "allowed_openai_params": ["reasoning_effort"],
    }


def get_superpower_pydantic_model(
    *,
    feature_provider_env: str | None = None,
    feature_model_env: str | None = None,
    brainclaw_profile=None,
):
    """Return the multimodal model used by SuperPower prompt builders.

    By default this inherits the normal MODEL_PROVIDER/MODEL_NAME settings.
    Individual prompt builders can override that with feature-specific env vars
    (for example GLOBAL_VIDEO_PROVIDER/GLOBAL_VIDEO_MODEL). Global
    SUPERPOWER_* env vars remain available for deployments that want one shared
    SuperPower provider without hard-coding Google/Gemini in code.
    """

    provider_override = (
        _clean_env_value(feature_provider_env)
        or _clean_env_value("SUPERPOWER_PROVIDER")
        or _clean_env_value("SUPERPOWER_MODEL_PROVIDER")
    )
    model_name_override = (
        _clean_env_value(feature_model_env)
        or _clean_env_value("SUPERPOWER_MODEL")
        or _clean_env_value("SUPERPOWER_MODEL_NAME")
    )
    extra_kwargs = (
        {"model_env": feature_model_env}
        if feature_model_env
        else {}
    )
    return get_pydantic_model(
        provider_override=provider_override,
        model_name_override=model_name_override,
        brainclaw_profile=brainclaw_profile,
        **extra_kwargs,
    )


def get_model_info() -> dict:
    """获取当前模型配置信息。"""
    provider = os.environ.get("MODEL_PROVIDER", "volcengine").lower()
    provider = PROVIDER_ALIASES.get(provider, provider)
    preset = PROVIDER_PRESETS.get(provider, {})

    return {
        "provider": provider,
        "model": os.environ.get("MODEL_NAME", preset.get("default_model", "unknown")),
        "base_url": os.environ.get("MODEL_BASE_URL", preset.get("base_url")),
        "timeout": int(os.environ.get("MODEL_TIMEOUT", preset.get("timeout", 120))),
    }


# Redis 配置
REDIS_URL = os.environ.get("REDIS_URL", "redis://localhost:6379")


# =============================================================================
# 基础配置
# =============================================================================

# 数据根目录，三类子目录 (output/state/runtime) 默认基于此目录派生
DATA_ROOT = os.path.abspath(os.environ.get("NOVELVIDEO_DATA_ROOT", "."))

# 使用绝对路径，确保 task worker 也能找到正确的目录
OUTPUT_DIR = os.path.abspath(
    os.environ.get("NOVELVIDEO_OUTPUT_DIR", os.path.join(DATA_ROOT, "output"))
)

# 状态文件目录 (data.db, cognee_system/, project_config.json)
STATE_DIR = os.path.abspath(
    os.environ.get("NOVELVIDEO_STATE_DIR", os.path.join(DATA_ROOT, "state"))
)

# 运行时临时目录 (日志、staging、temp panels)
RUNTIME_DIR = os.path.abspath(
    os.environ.get("NOVELVIDEO_RUNTIME_DIR", os.path.join(DATA_ROOT, "runtime"))
)

# =============================================================================
# OSS presign 配置
# =============================================================================

OSS_ENDPOINT = os.environ.get("OSS_ENDPOINT")
OSS_PUBLIC_ENDPOINT = os.environ.get("OSS_PUBLIC_ENDPOINT")
OSS_BUCKET = os.environ.get("OSS_BUCKET")
OSS_ACCESS_KEY_ID = os.environ.get("OSS_ACCESS_KEY_ID")
OSS_ACCESS_KEY_SECRET = os.environ.get("OSS_ACCESS_KEY_SECRET")
OSS_OBJECT_PREFIX = os.environ.get("OSS_OBJECT_PREFIX", "output")
DOWNLOAD_VIA_OSS = os.environ.get("DOWNLOAD_VIA_OSS", "1") not in {
    "0",
    "false",
    "False",
    "",
}
STATIC_VIA_OSS = os.environ.get("STATIC_VIA_OSS", "1") not in {
    "0",
    "false",
    "False",
    "",
}
OSS_STATIC_REQUIRE_READY = os.environ.get("OSS_STATIC_REQUIRE_READY", "1") not in {
    "0",
    "false",
    "False",
    "",
}
OSS_STATIC_READY_PROBE_ATTEMPTS = int(
    os.environ.get("OSS_STATIC_READY_PROBE_ATTEMPTS", "3")
)
OSS_STATIC_READY_PROBE_DELAY_SECONDS = float(
    os.environ.get("OSS_STATIC_READY_PROBE_DELAY_SECONDS", "0.15")
)
OSS_PRESIGN_EXPIRES = int(os.environ.get("OSS_PRESIGN_EXPIRES", "900"))
OSS_STATIC_PRESIGN_EXPIRES = int(os.environ.get("OSS_STATIC_PRESIGN_EXPIRES", "3600"))


# =============================================================================
# IndexTTS2 配置
# =============================================================================

INDEXTTS2_PROVIDER = (
    os.environ.get("INDEXTTS2_PROVIDER", "newapi").strip().lower() or "newapi"
)
if INDEXTTS2_PROVIDER not in {"newapi", "fal"}:
    INDEXTTS2_PROVIDER = "newapi"
FAL_API_KEY = os.environ.get("FAL_API_KEY", "") or os.environ.get("FAL_KEY", "")
INDEXTTS2_FAL_ENDPOINT = os.environ.get(
    "INDEXTTS2_FAL_ENDPOINT",
    "https://fal.run/fal-ai/index-tts-2/text-to-speech",
)
INDEXTTS2_TIMEOUT_SECONDS = float(os.environ.get("INDEXTTS2_TIMEOUT_SECONDS", "1800"))

NEWAPI_BASE_URL = os.environ.get("NEWAPI_BASE_URL", "")
NEWAPI_API_KEY = os.environ.get("NEWAPI_API_KEY", "")


def get_effective_newapi_gateway_config():
    """Return the selected NewAPI runtime gateway credentials."""
    from novelvideo.model_gateway_settings import get_effective_newapi_config

    return get_effective_newapi_config(
        official_api_key=NEWAPI_API_KEY,
    )


def get_newapi_runtime_credentials(
    *,
    api_key_override: str | None = None,
    base_url_override: str | None = None,
    env_api_key: str = "NEWAPI_API_KEY",
    env_base_url: str = "NEWAPI_BASE_URL",
) -> tuple[str, str]:
    """Resolve NewAPI credentials from the edition's effective gateway.

    CE reads dynamic credentials from settings.db and never falls back to the
    process environment. EE's deployment-time gateway remains environment
    backed. Explicit per-call overrides remain available for isolated tools.
    """

    gateway = get_effective_newapi_gateway_config()
    environment_backed = gateway.source == "environment"
    api_key = (
        str(api_key_override or "").strip()
        or str(gateway.api_key or "").strip()
        or (
            os.environ.get(env_api_key, "").strip()
            or NEWAPI_API_KEY
            or os.environ.get("MODEL_API_KEY", "").strip()
            or os.environ.get("OPENAI_API_KEY", "").strip()
            if environment_backed
            else ""
        )
    )
    base_url = (
        str(base_url_override or "").strip().rstrip("/")
        or str(gateway.base_url or "").strip()
        or (
            os.environ.get(env_base_url, "").strip().rstrip("/")
            or str(NEWAPI_BASE_URL or "").strip().rstrip("/")
            or os.environ.get("MODEL_BASE_URL", "").strip().rstrip("/")
            if environment_backed
            else ""
        )
    )
    return api_key, base_url


INDEXTTS2_NEWAPI_MODEL = os.environ.get("INDEXTTS2_NEWAPI_MODEL", "index-tts-2")
INDEXTTS2_RECORD_PROVIDER = "newapi" if INDEXTTS2_PROVIDER == "newapi" else "fal.ai"
INDEXTTS2_RECORD_MODEL = (
    INDEXTTS2_NEWAPI_MODEL if INDEXTTS2_PROVIDER == "newapi" else "IndexTTS2"
)
NEWAPI_IMAGE_MODEL = os.environ.get("NEWAPI_IMAGE_MODEL", "LingShan-G2")
NEWAPI_NANOBANANA2_MODEL = os.environ.get("NEWAPI_NANOBANANA2_MODEL", "LingShan-NB-2")
SCENE_MASTER_IMAGE_PROVIDER = (
    os.environ.get("SCENE_MASTER_IMAGE_PROVIDER", "").strip().lower() or "newapi"
)
SCENE_MASTER_IMAGE_MODEL = os.environ.get("SCENE_MASTER_IMAGE_MODEL", "")
SCENE_REVERSE_MASTER_IMAGE_PROVIDER = (
    os.environ.get("SCENE_REVERSE_MASTER_IMAGE_PROVIDER", "").strip().lower()
    or "newapi"
)
SCENE_REVERSE_MASTER_IMAGE_MODEL = os.environ.get(
    "SCENE_REVERSE_MASTER_IMAGE_MODEL", ""
)
SCENE_360_IMAGE_PROVIDER = (
    os.environ.get("SCENE_360_IMAGE_PROVIDER", "").strip().lower() or "newapi"
)
SCENE_360_IMAGE_MODEL = os.environ.get("SCENE_360_IMAGE_MODEL", "")
PROP_REF_IMAGE_PROVIDER = (
    os.environ.get("PROP_REF_IMAGE_PROVIDER", "").strip().lower() or "newapi"
)
PROP_REF_IMAGE_MODEL = os.environ.get("PROP_REF_IMAGE_MODEL", "")


# =============================================================================
# 火山引擎图像生成配置
# =============================================================================

VOLCENGINE_VISUAL_API_KEY = os.environ.get(
    "VOLCENGINE_VISUAL_API_KEY"
) or os.environ.get("ARK_API_KEY")
VOLCENGINE_VISUAL_ENDPOINT = os.environ.get(
    "VOLCENGINE_VISUAL_ENDPOINT", "https://ark.cn-beijing.volces.com/api/v3"
)

SEEDREAM_MODEL = os.environ.get("SEEDREAM_MODEL", "doubao-seedream-4-5-251128")
SEEDEDIT_MODEL = os.environ.get("SEEDEDIT_MODEL", "doubao-seededit-3-0-i2i-250628")

IMAGE_DEFAULT_WIDTH = int(os.environ.get("IMAGE_DEFAULT_WIDTH", "1440"))
IMAGE_DEFAULT_HEIGHT = int(os.environ.get("IMAGE_DEFAULT_HEIGHT", "2560"))
IMAGE_DEFAULT_STYLE = os.environ.get("IMAGE_DEFAULT_STYLE", "chinese_period_drama")

# 角色参考图生成模型选择
# "nanobanana" - 使用 Nano Banana Pro (Gemini)，与网格生成同一模型，一致性更好
# "seedream" - 使用 Seedream 4.5 (火山引擎)，质量高但与网格生成跨模型
CHARACTER_IMAGE_MODEL = os.environ.get("CHARACTER_IMAGE_MODEL", "nanobanana")

# 风格预设统一由 src/novelvideo/styles/presets/*.json 提供。


def get_style_preset(
    style: str = None,
    *,
    username: str | None = None,
    project: str | None = None,
    project_dir: str | None = None,
    state_dir: str | Path | None = None,
) -> dict:
    """获取视觉风格预设配置。

    Args:
        style: 风格名称，默认使用 IMAGE_DEFAULT_STYLE

    Returns:
        风格预设字典
    """
    style = style or IMAGE_DEFAULT_STYLE

    from novelvideo.services.style_service import StyleService

    config = StyleService.get_style(
        style,
        username=username,
        project=project,
        project_dir=project_dir,
        state_dir=state_dir,
    )
    if not config:
        raise KeyError(f"Style '{style}' not found")
    return config.to_legacy_dict()


# =============================================================================
# LLM 临时媒体中转（给 newAPI/视觉模型拉取本地参考图）
# =============================================================================

MEDIA_RELAY_PROVIDER = (
    os.environ.get("MEDIA_RELAY_PROVIDER", "aliyun_oss").strip().lower()
)
MEDIA_RELAY_TTL_SECONDS = int(os.environ.get("MEDIA_RELAY_TTL_SECONDS", "1800"))

# No pre-filled bucket/endpoint: a fresh install must show empty media
# storage fields, never the upstream author's bucket. Operators fill in
# their own values (or set the env vars); empty means unconfigured.
OSS_RELAY_ENDPOINT = os.environ.get("OSS_RELAY_ENDPOINT", "")
OSS_RELAY_BUCKET = os.environ.get("OSS_RELAY_BUCKET", "")
OSS_RELAY_AK = os.environ.get("OSS_RELAY_AK", "")
OSS_RELAY_SK = os.environ.get("OSS_RELAY_SK", "")

CLOUDINARY_RELAY_CLOUD_NAME = os.environ.get("CLOUDINARY_RELAY_CLOUD_NAME", "")
CLOUDINARY_RELAY_API_KEY = os.environ.get("CLOUDINARY_RELAY_API_KEY", "")
CLOUDINARY_RELAY_API_SECRET = os.environ.get("CLOUDINARY_RELAY_API_SECRET", "")
CLOUDINARY_RELAY_FOLDER = os.environ.get("CLOUDINARY_RELAY_FOLDER", "")


def get_style_labels() -> dict[str, str]:
    """获取风格 ID -> 显示标签的映射。

    Returns:
        {style_id: label} 字典
    """
    from novelvideo.services.style_service import StyleService

    return StyleService.get_style_labels()


def list_available_styles() -> list[dict]:
    """列出所有可用风格（预设 + 自定义）。

    Returns:
        风格列表，每项包含 {id, name, label, type}
    """
    from novelvideo.services.style_service import StyleService

    return StyleService.list_all_styles()


def get_image_config() -> dict:
    """获取图像生成配置。"""
    from novelvideo.services.style_service import StyleService

    all_styles = StyleService.list_all_styles()
    style_presets = {
        s["id"]: StyleService.get_legacy_style_preset(s["id"]) for s in all_styles
    }

    return {
        "api_key": VOLCENGINE_VISUAL_API_KEY,
        "endpoint": VOLCENGINE_VISUAL_ENDPOINT,
        "seedream_model": SEEDREAM_MODEL,
        "seededit_model": SEEDEDIT_MODEL,
        "default_width": IMAGE_DEFAULT_WIDTH,
        "default_height": IMAGE_DEFAULT_HEIGHT,
        "default_style": IMAGE_DEFAULT_STYLE,
        "style_presets": style_presets,
        "character_image_model": CHARACTER_IMAGE_MODEL,
        "character_image_selection": get_character_image_selection(),
    }


def get_character_image_model() -> str:
    """获取角色参考图生成模型类型。

    Returns:
        "nanobanana" 或 "seedream"
    """
    return CHARACTER_IMAGE_MODEL


# =============================================================================
# TTS 配置
# =============================================================================

TTS_PROVIDER = os.environ.get("TTS_PROVIDER", "cosyvoice")  # 默认 CosyVoice
EDGE_TTS_VOICE = os.environ.get("EDGE_TTS_VOICE", "zh-CN-XiaoxiaoNeural")
VOLCENGINE_TTS_ENDPOINT = os.environ.get(
    "VOLCENGINE_TTS_ENDPOINT", "https://openspeech.bytedance.com/api/v1/tts"
)

# CosyVoice 配置（阿里云 DashScope）
COSYVOICE_MODEL = os.environ.get("COSYVOICE_MODEL", "cosyvoice-v3-flash")
COSYVOICE_VOICE = os.environ.get("COSYVOICE_VOICE", "longxiaoxia_v3")
DASHSCOPE_API_KEY = os.environ.get("DASHSCOPE_API_KEY")

# CosyVoice 语速倍率（范围 [0.5, 2.0]，1.0 为标准速度）
COSYVOICE_SPEECH_RATE = float(os.environ.get("COSYVOICE_SPEECH_RATE", "1.2"))

# TTS 语速估算（实测 1.0x 均值 4.45 字/秒 × 1.3x 加速 ≈ 5.8 字/秒）
TTS_CHARS_PER_SECOND = float(os.environ.get("TTS_CHARS_PER_SECOND", "5.8"))

# Dialogue beat TTS 配置（角色台词使用不同语速）
COSYVOICE_DIALOGUE_SPEECH_RATE = float(
    os.environ.get("COSYVOICE_DIALOGUE_SPEECH_RATE", "1.0")
)
TTS_DIALOGUE_CHARS_PER_SECOND = float(
    os.environ.get("TTS_DIALOGUE_CHARS_PER_SECOND", "4.45")
)


def get_tts_config() -> dict:
    """获取 TTS 配置。"""
    return {
        "provider": TTS_PROVIDER,
        # Edge TTS
        "default_voice": EDGE_TTS_VOICE,
        "rate": os.environ.get("TTS_RATE", "+0%"),
        "pitch": os.environ.get("TTS_PITCH", "+0Hz"),
        "volcengine_endpoint": VOLCENGINE_TTS_ENDPOINT,
        "volcengine_api_key": VOLCENGINE_VISUAL_API_KEY,
        # CosyVoice
        "cosyvoice_model": COSYVOICE_MODEL,
        "cosyvoice_voice": COSYVOICE_VOICE,
        "cosyvoice_speech_rate": COSYVOICE_SPEECH_RATE,
        "dashscope_api_key": DASHSCOPE_API_KEY,
    }


# =============================================================================
# Fish Audio S2 配置（情感语音合成）
# =============================================================================

FISH_AUDIO_API_KEY = os.environ.get("FISH_AUDIO_API_KEY")
FISH_AUDIO_SPEED = float(os.environ.get("FISH_AUDIO_SPEED", "1.0"))

# Fish Audio 声音预设 (8 种: age_group × gender)
FISH_VOICE_PRESETS = {
    "child_male": os.environ.get("FISH_VOICE_CHILD_MALE", ""),
    "child_female": os.environ.get("FISH_VOICE_CHILD_FEMALE", ""),
    "youth_male": os.environ.get("FISH_VOICE_YOUTH_MALE", ""),
    "youth_female": os.environ.get("FISH_VOICE_YOUTH_FEMALE", ""),
    "middle_male": os.environ.get("FISH_VOICE_MIDDLE_MALE", ""),
    "middle_female": os.environ.get("FISH_VOICE_MIDDLE_FEMALE", ""),
    "elder_male": os.environ.get("FISH_VOICE_ELDER_MALE", ""),
    "elder_female": os.environ.get("FISH_VOICE_ELDER_FEMALE", ""),
}


def get_fish_voice_id(age_group: str, gender: str) -> str:
    """根据年龄段+性别获取预设 voice ID。

    两条抽取路写出的性别写法不同：legacy 的角色补全提示词要的是「男/女」,
    structured_v1 的抽取器要的是 ``male``/``female``。只认中文会把每一个
    structured 项目的女性角色都配成男声，所以两种写法都要认。
    """
    text = str(gender or "").strip().lower()
    gender_key = "female" if ("女" in text or "female" in text) else "male"
    return FISH_VOICE_PRESETS.get(f"{age_group}_{gender_key}", "")


# =============================================================================
# 视频合成配置
# =============================================================================

FFMPEG_PATH = os.environ.get("FFMPEG_PATH", "ffmpeg")
VIDEO_FPS = int(os.environ.get("VIDEO_FPS", "30"))
VIDEO_WIDTH = int(os.environ.get("VIDEO_WIDTH", "1080"))
VIDEO_HEIGHT = int(os.environ.get("VIDEO_HEIGHT", "1920"))
VIDEO_CODEC = os.environ.get("VIDEO_CODEC", "libx264")
VIDEO_AUDIO_CODEC = os.environ.get("VIDEO_AUDIO_CODEC", "aac")
VIDEO_BITRATE = os.environ.get("VIDEO_BITRATE", "4M")

KEN_BURNS_ZOOM_RANGE = (1.0, 1.15)
KEN_BURNS_PAN_SPEED = 0.02

# =============================================================================
# AI 视频生成配置（图生视频）
# =============================================================================


def _csv_env(name: str, default: str) -> list[str]:
    values = [item.strip() for item in os.environ.get(name, default).split(",")]
    return [item for item in values if item]


# newAPI 视频网关。VIDEO_BACKEND 使用 newapi_<model> 时会通过 NEWAPI_BASE_URL 调用。
NEWAPI_VIDEO_MODELS = _csv_env(
    "NEWAPI_VIDEO_MODELS",
    "seedance-1.0-pro-fast,seedance-1.5-pro,seedance-2.0,seedance-2.0-fast,seedance-2.0-value,seedance-2.0-fast-value,happyhorse-1.0,seedance-2.0-mini",
)
DEFAULT_VIDEO_MODEL = os.environ.get(
    "DEFAULT_VIDEO_MODEL",
    os.environ.get("NEWAPI_VIDEO_MODEL", NEWAPI_VIDEO_MODELS[0]),
).strip()
NEWAPI_VIDEO_MODEL = os.environ.get("NEWAPI_VIDEO_MODEL", DEFAULT_VIDEO_MODEL).strip()
NEWAPI_VIDEO_RESOLUTION = os.environ.get("NEWAPI_VIDEO_RESOLUTION", "720p")
NEWAPI_VIDEO_AUDIO_MODELS = _csv_env(
    "NEWAPI_VIDEO_AUDIO_MODELS",
    "seedance-1.5-pro,seedance-2.0,seedance-2.0-fast,seedance-2.0-value,seedance-2.0-fast-value,seedance-2.0-mini",
)
NEWAPI_VIDEO_DURATION_BOUNDS = os.environ.get(
    "NEWAPI_VIDEO_DURATION_BOUNDS",
    "seedance-1.0-pro-fast:2-12,seedance-1.5-pro:4-12,seedance-2.0:4-15,seedance-2.0-fast:4-15,seedance-2.0-value:4-15,seedance-2.0-fast-value:4-15,happyhorse-1.0:3-15,seedance-2.0-mini:4-15",
).strip()

# 视频生成后端: newapi_seedance-1.0-pro-fast (默认), newapi_seedance-2.0-fast,
# comfyui, seedance_fast, seedance_pro, seedance_pro_silent, grok_720
VIDEO_BACKEND = os.environ.get("VIDEO_BACKEND", f"newapi_{DEFAULT_VIDEO_MODEL}")

# Seedance 模型（火山方舟）
SEEDANCE_FAST_MODEL = os.environ.get(
    "SEEDANCE_FAST_MODEL", "doubao-seedance-1-0-pro-fast-251015"
)
SEEDANCE_PRO_MODEL = os.environ.get(
    "SEEDANCE_PRO_MODEL", "doubao-seedance-1-5-pro-251215"
)

# HuiMeng 视频聚合 API
HUIMENGI_BASE_URL = os.environ.get("HUIMENGI_BASE_URL", "https://api.huimengi.com")
HUIMENGI_VIDEO_RESOLUTION = os.environ.get("HUIMENGI_VIDEO_RESOLUTION", "720p")
HUIMENGI_VIDEO_GENERATE_AUDIO = os.environ.get(
    "HUIMENGI_VIDEO_GENERATE_AUDIO", "false"
).lower() in ("true", "1", "yes")

# ComfyUI 本地视频生成服务
COMFYUI_VIDEO_URL = os.environ.get("COMFYUI_VIDEO_URL", "http://localhost:9527")

# ComfyUI 工作流类型: gguf (低显存，~8GB) 或 fp8 (高质量，~16GB)
# - gguf: 使用 GGUF 量化模型，适合显存较小的 GPU
# - fp8: 使用 fp8 精度模型，质量更好，支持 FLF (首尾帧) 模式
COMFYUI_WORKFLOW = os.environ.get("COMFYUI_WORKFLOW", "gguf")

# ComfyUI 是否使用 SSL（HTTPS/WSS），云服务器通常需要开启
COMFYUI_USE_SSL = os.environ.get("COMFYUI_USE_SSL", "false").lower() in (
    "true",
    "1",
    "yes",
)

# 默认视频分辨率（竖屏）
VIDEO_RESOLUTION = os.environ.get("VIDEO_RESOLUTION", "720x1280")

# 分辨率预设
VIDEO_RESOLUTION_PRESETS = {
    "720x1280": {"width": 720, "height": 1280, "label": "720p 竖屏"},
    "1080x1920": {"width": 1080, "height": 1920, "label": "1080p 竖屏"},
}


def get_video_generation_config() -> dict:
    """获取 AI 视频生成（图生视频）配置。"""
    resolution = VIDEO_RESOLUTION_PRESETS.get(
        VIDEO_RESOLUTION, VIDEO_RESOLUTION_PRESETS["720x1280"]
    )
    return {
        "backend": VIDEO_BACKEND,
        "huimengi_base_url": HUIMENGI_BASE_URL,
        "huimengi_video_resolution": HUIMENGI_VIDEO_RESOLUTION,
        "newapi_base_url": NEWAPI_BASE_URL,
        "newapi_video_models": list(NEWAPI_VIDEO_MODELS),
        "newapi_video_model": NEWAPI_VIDEO_MODEL,
        "newapi_video_resolution": NEWAPI_VIDEO_RESOLUTION,
        "comfyui_url": COMFYUI_VIDEO_URL,
        "comfyui_workflow": COMFYUI_WORKFLOW,
        "comfyui_use_ssl": COMFYUI_USE_SSL,
        "resolution": VIDEO_RESOLUTION,
        "width": resolution["width"],
        "height": resolution["height"],
        "resolution_presets": VIDEO_RESOLUTION_PRESETS,
    }


def get_video_config() -> dict:
    """获取视频配置。"""
    return {
        "ffmpeg_path": FFMPEG_PATH,
        "fps": VIDEO_FPS,
        "width": VIDEO_WIDTH,
        "height": VIDEO_HEIGHT,
        "codec": VIDEO_CODEC,
        "audio_codec": VIDEO_AUDIO_CODEC,
        "bitrate": VIDEO_BITRATE,
        "ken_burns_zoom_range": KEN_BURNS_ZOOM_RANGE,
        "ken_burns_pan_speed": KEN_BURNS_PAN_SPEED,
    }


# =============================================================================
# 图像生成配置（Google / OpenRouter / OpenAI / HuiMeng）
# =============================================================================

GOOGLE_AI_API_KEY = os.environ.get("GOOGLE_AI_API_KEY")
OPENROUTER_API_KEY = os.environ.get("OPENROUTER_API_KEY")
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY")
HUIMENGI_API_KEY = os.environ.get("HUIMENGI_API_KEY")
OPENROUTER_GPT_IMAGE2_MODEL = os.environ.get(
    "OPENROUTER_GPT_IMAGE2_MODEL", "openai/gpt-5.4-image-2"
)
OPENROUTER_NANOBANANA2_MODEL = os.environ.get(
    "OPENROUTER_NANOBANANA2_MODEL", "google/gemini-3.1-flash-image-preview"
)

# 图像生成 Provider: "google" / "openrouter" / "openai" / "huimeng"
# OpenRouter 价格: $0.002/图 (2K) vs Google 官方 $0.134/图 (2K)
NANOBANANA_PROVIDER = os.environ.get("NANOBANANA_PROVIDER", "openrouter")


NANOBANANA_MODEL = os.environ.get("NANOBANANA_MODEL", "gemini-3.1-flash-image-preview")
OPENAI_IMAGE_MODEL = os.environ.get("OPENAI_IMAGE_MODEL", "gpt-image-2")
HUIMENG_IMAGE_MODEL = os.environ.get("HUIMENG_IMAGE_MODEL", "image-2")
HUIMENG_IMAGE_OFFICIAL_MODEL = os.environ.get(
    "HUIMENG_IMAGE_OFFICIAL_MODEL", "image-2-official"
)
HUIMENG_NANOBANANA2_MODEL = os.environ.get("HUIMENG_NANOBANANA2_MODEL", "nb-2")
SCENE_360_PROVIDER = os.environ.get("SCENE_360_PROVIDER") or NANOBANANA_PROVIDER
SCENE_360_HUIMENG_MODEL = os.environ.get("SCENE_360_HUIMENG_MODEL", HUIMENG_IMAGE_MODEL)
SCENE_ASSET_PROVIDER = os.environ.get("SCENE_ASSET_PROVIDER") or NANOBANANA_PROVIDER
SCENE_ASSET_MODEL = os.environ.get("SCENE_ASSET_MODEL", "")
OPENAI_IMAGE_QUALITY = os.environ.get("OPENAI_IMAGE_QUALITY", "medium")
DEFAULT_IMAGE_SELECTION = "newapi_gpt_image2"
CHARACTER_IMAGE_SELECTION = os.environ.get(
    "CHARACTER_IMAGE_SELECTION"
) or os.environ.get("DEFAULT_CHARACTER_IMAGE_SELECTION")

IMAGE_GENERATION_SELECTIONS: dict[str, dict[str, str]] = {
    "huimeng_gpt_image2": {
        "label": "HuiMeng GPT Image 2",
        "provider": "huimeng",
        "model": HUIMENG_IMAGE_MODEL,
    },
    "huimeng_image2_official": {
        "label": "HuiMeng Image 2 Official",
        "provider": "huimeng",
        "model": HUIMENG_IMAGE_OFFICIAL_MODEL,
    },
    "huimeng_nanobanana2": {
        "label": "HuiMeng NanoBanana 2",
        "provider": "huimeng",
        "model": HUIMENG_NANOBANANA2_MODEL,
    },
    "openai_gpt_image2": {
        "label": "OpenAI GPT Image 2",
        "provider": "openai",
        "model": OPENAI_IMAGE_MODEL,
    },
    "openrouter_gpt_image2": {
        "label": "OpenRouter GPT Image 2",
        "provider": "openrouter",
        "model": OPENROUTER_GPT_IMAGE2_MODEL,
    },
    "openrouter_nanobanana2": {
        "label": "OpenRouter NanoBanana 2",
        "provider": "openrouter",
        "model": OPENROUTER_NANOBANANA2_MODEL,
    },
    "newapi_gpt_image2": {
        "label": "LingShan-G2",
        "provider": "newapi",
        "model": NEWAPI_IMAGE_MODEL,
    },
    "newapi_nanobanana2": {
        "label": "LingShan-NB-2",
        "provider": "newapi",
        "model": NEWAPI_NANOBANANA2_MODEL,
    },
}

VISIBLE_IMAGE_GENERATION_SELECTION_KEYS = (
    "newapi_gpt_image2",
    "newapi_nanobanana2",
)

LEGACY_IMAGE_GENERATION_SELECTION_ALIASES = {
    "huimeng_gpt_image2": "newapi_gpt_image2",
    "huimeng_image2_official": "newapi_gpt_image2",
    "openai_gpt_image2": "newapi_gpt_image2",
    "openrouter_gpt_image2": "newapi_gpt_image2",
    "huimeng_nanobanana2": "newapi_nanobanana2",
    "openrouter_nanobanana2": "newapi_nanobanana2",
    "nanobanana": "newapi_nanobanana2",
    "seedream": "newapi_gpt_image2",
}

# 网格生成模式配置
# 竖屏 Panel 模式（每格竖屏，适合 I2V）：
# "1x1" - 单张生成（1K 分辨率，panel 高度 1376）
# "1x3" - 横向三格（panel 高度 877，竖屏 0.78）
# "1x4" - 横向四格（panel 高度 1097，竖屏 0.58）官方推荐 3-4 panel comic
# "3x2" - 6 panels（panel 高度 1365 ✓，竖屏 0.84）
# "4x3" - 12 panels（panel 高度 1024 ✓，竖屏 0.75）最优
# "5x4" - 20 panels（panel 高度 819，竖屏 0.70）
# 正方形 Panel 模式：
# "2x2" - 紧凑四格
# "3x3" - 分批生成（更稳定）
# "4x4" - 分批生成（中等，panel 高度 1024 ✓）
# "5x5" - 批量生成，最大 25 面板
GRID_MODE = os.environ.get("GRID_MODE", "1x1")

# 网格尺寸配置表
# 格式: mode -> (rows, cols, batch_size)
MODE_CONFIG = {
    # 竖屏 Panel 模式（每格竖屏，适合 I2V）
    "1x1": (1, 1, 1),
    "1x2": (1, 2, 2),  # panel 0.89 竖屏
    "1x3": (1, 3, 3),  # panel 0.78 竖屏 ✓
    "1x4": (1, 4, 4),  # panel 0.58 竖屏 ✓ 官方推荐
    "3x2": (3, 2, 6),  # panel 0.84 竖屏, 高度 1365 ✓
    "4x3": (4, 3, 12),  # panel 0.75 竖屏 ✓ 最优
    "5x4": (5, 4, 20),  # panel 0.70 竖屏 ✓
    # 正方形 Panel 模式
    "2x2": (2, 2, 4),
    "3x3": (3, 3, 9),
    "4x4": (4, 4, 16),
    "5x5": (5, 5, 25),
}

# 网格尺寸配置（根据 GRID_MODE 自动设置）
if GRID_MODE in MODE_CONFIG:
    GRID_ROWS, GRID_COLS, GRID_BATCH_SIZE = MODE_CONFIG[GRID_MODE]
else:
    # 默认使用 1x1
    GRID_ROWS, GRID_COLS, GRID_BATCH_SIZE = 1, 1, 1
GRID_TOTAL_PANELS = 25  # 动态优化时的最大面板数


def _custom_image_generation_selections() -> tuple[dict[str, dict[str, str]], bool]:
    """Load enabled custom CE image models as image-selection entries."""
    try:
        from novelvideo.shared.runtime_env import is_ce_effective

        if not is_ce_effective():
            return {}, False
        from novelvideo.model_gateway_settings import (
            MODE_CUSTOM,
            get_effective_newapi_config,
            get_newapi_media_model_mappings,
            is_media_models_catalog_replaced,
        )

        mappings = get_newapi_media_model_mappings()
        replaced = (
            is_media_models_catalog_replaced()
            and get_effective_newapi_config().mode == MODE_CUSTOM
        )
    except (ImportError, RuntimeError, ValueError):
        return {}, False

    entries: dict[str, dict[str, str]] = {}
    for model_id, mapping in sorted(
        mappings.items(),
        key=lambda pair: (
            int(pair[1].get("sortOrder") or 100)
            if isinstance(pair[1], dict)
            else 100,
            pair[0],
        ),
    ):
        if not isinstance(mapping, dict):
            continue
        if str(mapping.get("mediaType") or "").strip().lower() != "image":
            continue
        if mapping.get("enabled") is False:
            continue
        provider = str(mapping.get("provider") or "").strip().lower()
        if not provider or provider == "comfyui":
            continue
        label = str(mapping.get("label") or model_id).strip() or model_id
        upstream_model = (
            str(mapping.get("upstreamModel") or model_id).strip() or model_id
        )
        entries[model_id] = {
            "label": label,
            "provider": "newapi",
            "model": model_id,
            "upstream_model": upstream_model,
        }
    return entries, replaced


def image_generation_selection_options() -> dict[str, str]:
    """Return UI labels for configured image-generation selections."""
    static_options = {
        key: IMAGE_GENERATION_SELECTIONS[key]["label"]
        for key in VISIBLE_IMAGE_GENERATION_SELECTION_KEYS
        if key in IMAGE_GENERATION_SELECTIONS
    }
    custom_entries, replaced = _custom_image_generation_selections()
    if not custom_entries:
        return static_options
    if replaced:
        return {key: entry["label"] for key, entry in custom_entries.items()}

    merged = dict(static_options)
    static_models = {
        IMAGE_GENERATION_SELECTIONS[key]["model"] for key in static_options
    }
    for key, entry in custom_entries.items():
        if key not in merged and entry["model"] not in static_models:
            merged[key] = entry["label"]
    return merged


def character_image_selection_options() -> dict[str, str]:
    """Return UI labels for character/identity image generation."""
    return image_generation_selection_options()


def _visible_image_generation_selection(
    value: str | None,
    *,
    options: dict[str, str] | None = None,
    custom_entries: dict[str, dict[str, str]] | None = None,
) -> str:
    candidate = str(value or "").strip()
    if not candidate:
        return ""
    opts = options if options is not None else image_generation_selection_options()
    if candidate in opts:
        return candidate
    alias = LEGACY_IMAGE_GENERATION_SELECTION_ALIASES.get(candidate)
    if alias and alias in opts:
        return alias
    custom = (
        custom_entries
        if custom_entries is not None
        else _custom_image_generation_selections()[0]
    )
    if candidate.startswith("newapi_"):
        stripped = candidate[len("newapi_") :].strip()
        if stripped in opts:
            return stripped
    for key, entry in custom.items():
        if key in opts and entry.get("upstream_model") == candidate:
            return key
    return ""


def _default_image_generation_selection(
    fallback: str | None = None,
    *,
    options: dict[str, str] | None = None,
    custom_entries: dict[str, dict[str, str]] | None = None,
) -> str:
    opts = options if options is not None else image_generation_selection_options()
    custom = (
        custom_entries
        if custom_entries is not None
        else _custom_image_generation_selections()[0]
    )
    for candidate in (
        fallback,
        DEFAULT_IMAGE_SELECTION,
        *opts.keys(),
        *VISIBLE_IMAGE_GENERATION_SELECTION_KEYS,
    ):
        selection = _visible_image_generation_selection(
            candidate,
            options=opts,
            custom_entries=custom,
        )
        if selection:
            return selection
    raise ValueError("No visible image generation selection configured.")


def normalize_image_generation_selection(
    value: str | None,
    *,
    fallback: str | None = None,
) -> str:
    opts = image_generation_selection_options()
    custom, _ = _custom_image_generation_selections()
    selection = _visible_image_generation_selection(
        value,
        options=opts,
        custom_entries=custom,
    )
    if selection:
        return selection
    return _default_image_generation_selection(
        fallback,
        options=opts,
        custom_entries=custom,
    )


def is_registered_image_generation_selection(value: str | None) -> bool:
    """Return whether value identifies a built-in or custom image selection."""
    candidate = str(value or "").strip()
    if not candidate:
        return False
    if candidate in IMAGE_GENERATION_SELECTIONS:
        return True
    custom, _ = _custom_image_generation_selections()
    if candidate in custom:
        return True
    if candidate.startswith("newapi_"):
        return candidate[len("newapi_") :].strip() in custom
    return False


def resolve_image_generation_selection_entry(
    value: str | None,
    *,
    fallback: str | None = None,
) -> dict[str, str]:
    """Resolve provider/model/label metadata for built-in or custom selections."""
    candidate = str(value or "").strip()
    if candidate in IMAGE_GENERATION_SELECTIONS:
        return IMAGE_GENERATION_SELECTIONS[candidate]
    custom, _ = _custom_image_generation_selections()
    if candidate in custom:
        return custom[candidate]
    if candidate.startswith("newapi_"):
        stripped = candidate[len("newapi_") :].strip()
        if stripped in custom:
            return custom[stripped]
    normalized = normalize_image_generation_selection(candidate, fallback=fallback)
    if normalized in IMAGE_GENERATION_SELECTIONS:
        return IMAGE_GENERATION_SELECTIONS[normalized]
    if normalized in custom:
        return custom[normalized]
    return IMAGE_GENERATION_SELECTIONS[DEFAULT_IMAGE_SELECTION]


def image_generation_selection_label(
    value: str | None, *, fallback: str | None = None
) -> str:
    selection = normalize_image_generation_selection(value, fallback=fallback)
    return resolve_image_generation_selection_entry(selection, fallback=fallback)[
        "label"
    ]


def get_character_image_selection() -> str:
    """Return the configured character/identity image source selection."""
    opts = character_image_selection_options()
    custom, _ = _custom_image_generation_selections()
    candidate = _visible_image_generation_selection(
        CHARACTER_IMAGE_SELECTION,
        options=opts,
        custom_entries=custom,
    )
    if candidate:
        return candidate

    legacy_model = str(CHARACTER_IMAGE_MODEL or "").strip()
    legacy_selection = _visible_image_generation_selection(
        legacy_model,
        options=opts,
        custom_entries=custom,
    )
    if legacy_selection:
        return legacy_selection

    return normalize_image_generation_selection(DEFAULT_IMAGE_SELECTION)


def normalize_character_image_selection(value: str | None) -> str:
    opts = character_image_selection_options()
    custom, _ = _custom_image_generation_selections()
    candidate = _visible_image_generation_selection(
        value,
        options=opts,
        custom_entries=custom,
    )
    if candidate:
        return candidate
    return get_character_image_selection()


def infer_image_generation_selection(
    provider: str | None,
    model: str | None,
    *,
    fallback: str | None = None,
) -> str:
    provider_norm = str(provider or "").strip().lower()
    model_norm = str(model or "").strip()
    custom, _ = _custom_image_generation_selections()
    for key, entry in custom.items():
        if model_norm in {entry["model"], entry.get("upstream_model")}:
            return key
    for key, entry in IMAGE_GENERATION_SELECTIONS.items():
        if entry["provider"] == provider_norm and entry["model"] == model_norm:
            return key
    if provider_norm == "openrouter" and model_norm in {
        NANOBANANA_MODEL,
        f"google/{NANOBANANA_MODEL}",
    }:
        return "openrouter_nanobanana2"
    if provider_norm == "huimeng" and model_norm == "image-2":
        return "huimeng_gpt_image2"
    if provider_norm == "huimeng" and model_norm == "image-2-official":
        return "huimeng_image2_official"
    return normalize_image_generation_selection(
        fallback, fallback=DEFAULT_IMAGE_SELECTION
    )


def _configured_character_image_model() -> str:
    """Return the first enabled NewAPI image model, if one is configured.

    The portrait/character image flow used to default to a hardcoded
    vendor model name. Resolve from the user's saved media mappings
    instead so the configured upstream model is used; return "" when
    nothing is configured so callers fall back to the default.
    """
    try:
        from novelvideo.model_gateway_settings import get_newapi_media_model_mappings

        mappings = get_newapi_media_model_mappings()
    except (ImportError, RuntimeError, ValueError):
        return ""
    configured = sorted(
        (
            (name, item)
            for name, item in mappings.items()
            if item.get("mediaType") == "image"
            and item.get("provider") != "comfyui"
            and item.get("enabled") is not False
        ),
        key=lambda pair: (int(pair[1].get("sortOrder") or 100), pair[0]),
    )
    if not configured:
        return ""
    name, item = configured[0]
    return str(item.get("upstreamModel") or name).strip()


def _image_provider_config(
    provider: str,
    *,
    model_override: str | None = None,
    selection_override: str | None = None,
) -> dict:
    if selection_override:
        selection = normalize_image_generation_selection(selection_override)
        entry = resolve_image_generation_selection_entry(selection)
        provider = entry["provider"]
        model = model_override or entry["model"]
    else:
        provider = (provider or "openrouter").lower()
        model = model_override or ""

    if provider == "openrouter":
        resolved_model = model or (
            f"google/{NANOBANANA_MODEL}"
            if not NANOBANANA_MODEL.startswith("google/")
            else NANOBANANA_MODEL
        )
        return {
            "provider": provider,
            "api_key": OPENROUTER_API_KEY,
            "model": resolved_model,
        }
    if provider in {"huimeng", "huimengi"}:
        return {
            "provider": "huimeng",
            "api_key": HUIMENGI_API_KEY,
            "model": model or HUIMENG_IMAGE_MODEL,
        }
    if provider == "openai":
        return {
            "provider": provider,
            "api_key": OPENAI_API_KEY,
            "model": model or OPENAI_IMAGE_MODEL,
        }
    if provider == "newapi":
        from novelvideo.model_gateway_settings import (
            is_direct_multi_channel_mode,
            is_media_models_catalog_replaced,
            resolve_direct_media_gateway_target,
        )

        direct_target = (
            resolve_direct_media_gateway_target(model, "image") if model else None
        )
        if direct_target is not None:
            return {
                "provider": provider,
                "api_key": direct_target.api_key,
                "model": direct_target.upstream_model,
                "base_url": direct_target.base_url,
            }
        if (
            not model_override
            and is_direct_multi_channel_mode()
            and is_media_models_catalog_replaced()
        ):
            fallback_model = _configured_character_image_model()
            if fallback_model:
                direct_target = resolve_direct_media_gateway_target(
                    fallback_model, "image"
                )
                if direct_target is not None:
                    return {
                        "provider": provider,
                        "api_key": direct_target.api_key,
                        "model": direct_target.upstream_model,
                        "base_url": direct_target.base_url,
                    }
        resolved_model = (
            model or _configured_character_image_model() or NEWAPI_IMAGE_MODEL
        )
        if resolved_model:
            direct_target = resolve_direct_media_gateway_target(
                resolved_model, "image"
            )
            if direct_target is not None:
                return {
                    "provider": provider,
                    "api_key": direct_target.api_key,
                    "model": direct_target.upstream_model,
                    "base_url": direct_target.base_url,
                }
        gateway = get_effective_newapi_gateway_config()
        return {
            "provider": provider,
            "api_key": gateway.api_key,
            "model": resolved_model,
            "base_url": gateway.base_url,
        }

    return {
        "provider": "google",
        "api_key": GOOGLE_AI_API_KEY,
        "model": model or NANOBANANA_MODEL,
    }


def get_grid_generation_config(
    selection_override: str | None = None,
    provider_override: str | None = None,
    model_override: str | None = None,
    image_size_override: str | None = None,
) -> dict:
    """获取网格生成配置。

    支持四种 Provider:
    - google: 直连 Google AI Studio (GOOGLE_AI_API_KEY)
    - openrouter: 通过 OpenRouter 代理 (OPENROUTER_API_KEY)，成本降低 60 倍
    - openai: 通过 OpenAI Image API (OPENAI_API_KEY)，默认 gpt-image-2
    - huimeng: 通过 HuiMeng Tasks API (HUIMENGI_API_KEY)

    环境变量:
    - NANOBANANA_PROVIDER: "google" / "openrouter" / "openai" / "huimeng"
    - GOOGLE_AI_API_KEY: Google AI Studio API Key
    - OPENROUTER_API_KEY: OpenRouter API Key
    - OPENAI_API_KEY: OpenAI API Key
    - HUIMENGI_API_KEY: HuiMeng API Key
    - OPENAI_IMAGE_MODEL: OpenAI Image API 模型，默认 gpt-image-2
    - HUIMENG_IMAGE_MODEL: HuiMeng 图片模型，默认 image-2
    """
    provider_config = _image_provider_config(
        provider_override or NANOBANANA_PROVIDER,
        model_override=model_override,
        selection_override=selection_override,
    )

    return {
        "provider": provider_config["provider"],
        "api_key": provider_config["api_key"],
        "model": provider_config["model"],
        "base_url": provider_config.get("base_url", ""),
        "openai_image_quality": OPENAI_IMAGE_QUALITY,
        "huimeng_image_quality": os.environ.get("HUIMENG_IMAGE_QUALITY", "medium"),
        "image_size": image_size_override or "1K",
        "mode": GRID_MODE,
        "rows": GRID_ROWS,
        "cols": GRID_COLS,
        "batch_size": GRID_BATCH_SIZE,
        "total_panels": GRID_TOTAL_PANELS,
    }


# =============================================================================
# 项目管理
# =============================================================================


def get_project_dir(project_name: str) -> str:
    """获取项目输出目录。"""
    return os.path.join(OUTPUT_DIR, project_name)


def ensure_project_dirs(project_name: str) -> dict[str, str]:
    """确保项目目录结构存在，返回资源目录路径。

    `project_name` 可为 `username/project` 或历史单目录格式 `project`。
    当包含用户名时，会同时确保 output/state/runtime 三类目录存在。
    """
    base_dir = os.path.abspath(get_project_dir(project_name))

    parts = project_name.split("/", 1)
    if len(parts) == 2:
        from novelvideo.utils.project_paths import ProjectPaths

        paths = ProjectPaths(parts[0], parts[1])
        paths.ensure_dirs()
        paths.bootstrap_from_legacy_output()

    dirs = {
        "base": base_dir,
        "graph": os.path.join(base_dir, "graph"),
        "assets": os.path.join(base_dir, "assets"),
        "characters": os.path.join(base_dir, "assets", "characters"),
        "scripts": os.path.join(base_dir, "scripts"),
        "images": os.path.join(base_dir, "images"),
        "frames": os.path.join(base_dir, "frames"),  # 首帧图片
        "audio": os.path.join(base_dir, "audio"),
        "videos": os.path.join(base_dir, "videos"),
    }

    for path in dirs.values():
        os.makedirs(path, exist_ok=True)

    return dirs


def ensure_project_dirs_at_paths(
    *,
    output_dir: str | os.PathLike[str],
    state_dir: str | os.PathLike[str],
    runtime_dir: str | os.PathLike[str],
) -> dict[str, str]:
    """Ensure project directories from registry paths without legacy bootstrap."""
    base_dir = os.path.abspath(os.fspath(output_dir))
    dirs = {
        "base": base_dir,
        "graph": os.path.join(base_dir, "graph"),
        "assets": os.path.join(base_dir, "assets"),
        "characters": os.path.join(base_dir, "assets", "characters"),
        "scripts": os.path.join(base_dir, "scripts"),
        "images": os.path.join(base_dir, "images"),
        "frames": os.path.join(base_dir, "frames"),
        "audio": os.path.join(base_dir, "audio"),
        "videos": os.path.join(base_dir, "videos"),
        "state": os.path.abspath(os.fspath(state_dir)),
        "runtime": os.path.abspath(os.fspath(runtime_dir)),
        "logs": os.path.join(os.path.abspath(os.fspath(runtime_dir)), "logs"),
        "staging": os.path.join(os.path.abspath(os.fspath(runtime_dir)), "staging"),
    }

    for path in dirs.values():
        os.makedirs(path, exist_ok=True)

    return dirs
