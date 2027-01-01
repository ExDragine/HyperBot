from __future__ import annotations

import json
import os
import tomllib
from collections.abc import Mapping, MutableMapping
from contextlib import contextmanager
from contextvars import Context, ContextVar
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar, Literal
from uuid import uuid4

import dotenv
from pydantic import BaseModel, ConfigDict, Field, PositiveInt, SecretStr, model_validator

from core.application.event_policy import EventConfig
from core.providers import adapter_protocol, default_profiles, infer_adapter, validate_profile_fields
from core.providers.base import API_MODES
from core.providers.deepseek.constants import DEFAULT_BASE_URL as DEEPSEEK_BASE_URL
from core.providers.openai import validate_native_decisions

CONFIG_VERSION = 2


def config_path() -> Path:
    return Path(os.getenv("HYPERBOT_CONFIG") or "env.toml")


class _FrozenConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class BotConfig(_FrozenConfig):
    name: str = ""
    system_prompt: str = ""


class ModelConfig(_FrozenConfig):
    model: str = ""
    provider: str = ""
    capabilities: tuple[str, ...] = ()


class ReasoningModelConfig(ModelConfig):
    reasoning_effort: str = ""


class MediaModelConfig(_FrozenConfig):
    model: str = ""
    provider: str = ""


class PaintModelConfig(MediaModelConfig):
    size: str = "auto"
    quality: str = "auto"


class VideoModelConfig(MediaModelConfig):
    size: str = "1280x720"
    seconds: str = "8"


class ModelsConfig(_FrozenConfig):
    basic: ReasoningModelConfig = Field(default_factory=ReasoningModelConfig)
    decision: ModelConfig = Field(
        default_factory=lambda: ModelConfig(
            model="deepseek-flash",
            provider="deepseek",
            capabilities=("text",),
        )
    )
    advanced: ReasoningModelConfig = Field(default_factory=ReasoningModelConfig)
    daily_news: ModelConfig = Field(
        default_factory=lambda: ModelConfig(
            model="deepseek-flash",
            provider="deepseek_responses",
            capabilities=("text",),
        )
    )
    paint: PaintModelConfig = Field(default_factory=lambda: PaintModelConfig(provider="openai"))
    video: VideoModelConfig = Field(default_factory=lambda: VideoModelConfig(provider="openai"))


class ProviderProfile(BaseModel):
    model_config = ConfigDict(frozen=True, extra="allow")

    type: str = ""
    api_mode: str = ""
    base_url: str = ""
    api_key: str = ""
    native_web_search: bool | None = None
    native_tool_search: bool | None = Field(default=None, strict=True)
    native_code_interpreter: bool = Field(default=True, strict=True)
    file_search_vector_stores: dict[str, list[str]] = Field(default_factory=dict)
    responses_store: bool = Field(default=False, strict=True)
    native_decisions: bool = Field(default=False, strict=True)
    structured_output_method: Literal["auto", "json_schema", "function_calling", "json_mode", "text_json"] = "auto"
    decision_extra_body: dict[str, Any] = Field(default_factory=dict)


class KeyConfig(_FrozenConfig):
    nasa_api_key: SecretStr = Field(default_factory=lambda: SecretStr("DEMO_KEY"))
    github_pat: SecretStr = Field(default_factory=lambda: SecretStr(""))


class FeatureConfig(_FrozenConfig):
    agent_enabled: bool = True
    paint_enabled: bool = True
    video_enabled: bool = True
    qq_text_canary_enabled: bool = False


class AgentConfig(_FrozenConfig):
    runtime: Literal["pydantic_ai"] = "pydantic_ai"
    reasoning_effort: str = "medium"
    message_image_text_threshold: int = Field(default=500, ge=1)
    message_media_fake_ip_fallback: bool = True


class SearchConfig(_FrozenConfig):
    enabled: bool = True
    provider: str = Field(default="deepseek_responses", min_length=1)
    base_url: str = DEEPSEEK_BASE_URL
    model: str = Field(default="deepseek-flash", min_length=1)
    timeout_seconds: float = Field(default=30.0, gt=0, le=120)
    content_preview_chars: int = Field(default=6000, ge=256, le=20000)
    max_content_chars: int = Field(default=24000, ge=256, le=100000)


class DocumentParsingConfig(_FrozenConfig):
    """DeepSeek OCR settings for incoming workspace files."""

    enabled: bool = True
    credentials_profile: str = "deepseek"
    purpose: Literal["text_recognition", "rich_layout_recognition"] = "text_recognition"
    max_files_per_message: int = Field(default=3, ge=1, le=10)
    max_file_bytes: int = Field(default=100 * 1024 * 1024, ge=1024, le=100 * 1024 * 1024)
    max_text_chars: int = Field(default=30000, ge=256, le=200000)
    timeout_seconds: float = Field(default=180, gt=0, le=600)


class _SpeechConfig(_FrozenConfig):
    openai_default_model: ClassVar[str]

    enabled: bool = False
    backend: Literal["deepseek", "openai"] = "deepseek"
    credentials_profile: str = Field(default="deepseek", min_length=1)
    model: str = ""

    @model_validator(mode="before")
    @classmethod
    def default_openai_profile(cls, values: Any) -> Any:
        if isinstance(values, Mapping) and values.get("backend") == "openai":
            model = values.get("model", "")
            if isinstance(model, str) and not model.strip():
                model = cls.openai_default_model
            return {"credentials_profile": "openai", **values, "model": model}
        return values


class SpeechRecognitionConfig(_SpeechConfig):
    openai_default_model: ClassVar[str] = "gpt-transcribe"

    timeout_seconds: float = Field(default=120, gt=0, le=600)
    max_audio_seconds: int = Field(default=120, ge=1, le=600)
    max_audio_bytes: int = Field(default=10 * 1024 * 1024, ge=1024, le=50 * 1024 * 1024)
    max_audio_per_message: int = Field(default=3, ge=1, le=10)
    max_transcript_chars: int = Field(default=8000, ge=1, le=20000)


class SpeechSynthesisConfig(_SpeechConfig):
    openai_default_model: ClassVar[str] = "gpt-realtime-2.1-mini"

    voice_id: str = Field(default="stella", min_length=1)

    @model_validator(mode="before")
    @classmethod
    def default_openai_voice(cls, values: Any) -> Any:
        if isinstance(values, Mapping) and values.get("backend") == "openai":
            model = str(values.get("model", "")).strip()
            voice = "marin" if not model or model.startswith("gpt-realtime-") else "alloy"
            return {"voice_id": voice, **values}
        return values

    @model_validator(mode="after")
    def validate_voice(self):
        if self.backend == "deepseek" and self.voice_id not in {"stella", "tide"}:
            raise ValueError("DeepSeek voice_id 必须为 stella 或 tide")
        return self

    timeout_seconds: float = Field(default=180, gt=0, le=600)
    max_text_chars: int = Field(default=300, ge=1, le=2000)
    max_audio_seconds: int = Field(default=60, ge=1, le=120)
    rate_limit_max_requests: int = Field(default=3, ge=1, le=100)
    rate_limit_window_seconds: int = Field(default=600, ge=1, le=86400)


class AccessPolicy(_FrozenConfig):
    whitelist_mode: bool = False
    whitelist_person_list: tuple[int | str, ...] = ()
    whitelist_group_list: tuple[int | str, ...] = ()
    blacklist_person_list: tuple[int | str, ...] = ()
    blacklist_group_list: tuple[int | str, ...] = ()


class AutoReplyPolicy(_FrozenConfig):
    whitelist_mode: bool = False
    whitelist_group_list: tuple[int | str, ...] = ()
    blacklist_group_list: tuple[int | str, ...] = ()


class ModelRates(_FrozenConfig):
    """USD per million text tokens. Cache writes default to regular input."""
    input: float = Field(ge=0, allow_inf_nan=False)
    output: float = Field(ge=0, allow_inf_nan=False)
    cache_read: float = Field(ge=0, allow_inf_nan=False)
    cache_write: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    cache_write_1h: float | None = Field(default=None, ge=0, allow_inf_nan=False)


class LimitConfig(_FrozenConfig):
    paint_rate_limit_max_requests: int = Field(default=3, ge=1)
    paint_rate_limit_window_seconds: int = Field(default=600, ge=1)
    video_rate_limit_max_requests: int = Field(default=1, ge=1)
    video_rate_limit_window_seconds: int = Field(default=900, ge=1)
    video_poll_interval_seconds: int = Field(default=15, ge=1)
    video_poll_timeout_seconds: int = Field(default=900, ge=1)
    agent_llm_timeout_seconds: int = Field(default=900, ge=1)
    agent_job_timeout_seconds: int = Field(default=3600, ge=1)
    agent_model_call_limit: int = Field(default=20, ge=1)
    agent_model_attempt_limit: int = Field(default=0, ge=0)
    agent_tool_budgets: dict[str, PositiveInt] = Field(default_factory=lambda: {
        "web_search": 8, "read_url": 12, "deepseek_web_search": 8, "deepseek_web_fetch": 12,
        "web_search_exa": 8, "web_fetch_exa": 12, "tavily_search": 8, "tavily_extract": 12,
        "search_messages": 5, "get_recent_conversation": 5, "get_history_messages": 5,
        "send_plain_text": 3, "send_private_message": 3, "send_group_message": 3,
        "get_paint": 3, "get_video": 2, "delegate_task": 4,
    })
    agent_tool_call_limit: int = Field(default=40, ge=1)
    private_queue_timeout_seconds: int = Field(default=0, ge=0)
    private_model_retry_reserve: int = Field(default=4, ge=0)
    group_model_retry_reserve: int = Field(default=4, ge=0)
    qq_weekly_usd_limit: float = Field(default=1.0, ge=0, allow_inf_nan=False)
    model_rates: dict[str, ModelRates] = Field(default_factory=dict)
    private_task_persistence: bool = True
    group_task_persistence: bool = True
    private_run_token_limit: int = Field(default=0, ge=0)
    private_run_usd_limit: float = Field(default=0, ge=0, allow_inf_nan=False)


class SessionConfig(_FrozenConfig):
    history_max_tokens: int = Field(default=4000, ge=1)
    history_window_fraction: float = Field(default=0.10, gt=0, le=1)


class NotificationConfig(_FrozenConfig):
    test_group_id: tuple[int | str, ...] = ()
    announce_group_id: tuple[int | str, ...] = ()
    apod_group_id: tuple[int | str, ...] = ()
    earth_now_group_id: tuple[int | str, ...] = ()
    news_summary_group_id: tuple[int | str, ...] = ()
    earthquake_group_id: tuple[int | str, ...] = ()
    nrc_merchant_group_id: tuple[int | str, ...] = ()


class StorageConfig(_FrozenConfig):
    query_message_numbers: int = Field(default=20, ge=1)
    image_enabled: bool = True
    image_ttl_days: int = Field(default=30, ge=1)
    media_ttl_days: int = Field(default=30, ge=1)
    max_inline_images: int = Field(default=4, ge=0)
    max_inline_media_bytes: int = Field(default=20 * 1024 * 1024, ge=0)
    image_auto_cleanup: bool = True


class DebugConfig(_FrozenConfig):
    agent_debug_mode: bool = False


class RemoteHarnessConfig(_FrozenConfig):
    host: str = "127.0.0.1"
    port: int = Field(default=8765, ge=1, le=65535)
    ca: str = ""
    cert: str = ""
    key: str = ""
    token: SecretStr = SecretStr("")


class HarnessConfig(_FrozenConfig):
    mode: Literal["local", "remote", "disabled"] = "local"
    auto_start: bool = True
    auto_restart: bool = True
    startup_timeout_seconds: int = Field(default=60, ge=1, le=600)
    state_dir: str = Field(default="state/harness", min_length=1)
    remote: RemoteHarnessConfig = Field(default_factory=RemoteHarnessConfig)


class HyperBotSettings(_FrozenConfig):
    harness: HarnessConfig = Field(default_factory=HarnessConfig)
    config_version: int = Field(default=CONFIG_VERSION, ge=CONFIG_VERSION, le=CONFIG_VERSION)
    bot: BotConfig = Field(default_factory=BotConfig)
    models: ModelsConfig = Field(default_factory=ModelsConfig)
    providers: dict[str, ProviderProfile] = Field(default_factory=dict)
    keys: KeyConfig = Field(default_factory=KeyConfig)
    features: FeatureConfig = Field(default_factory=FeatureConfig)
    agent: AgentConfig = Field(default_factory=AgentConfig)
    search: SearchConfig = Field(default_factory=SearchConfig)
    document_parsing: DocumentParsingConfig = Field(default_factory=DocumentParsingConfig)
    speech_recognition: SpeechRecognitionConfig = Field(default_factory=SpeechRecognitionConfig)
    speech_synthesis: SpeechSynthesisConfig = Field(default_factory=SpeechSynthesisConfig)
    agent_policy: AccessPolicy = Field(default_factory=AccessPolicy)
    auto_reply_policy: AutoReplyPolicy = Field(default_factory=AutoReplyPolicy)
    paint_policy: AccessPolicy = Field(default_factory=AccessPolicy)
    limits: LimitConfig = Field(default_factory=LimitConfig)
    sessions: SessionConfig = Field(default_factory=SessionConfig)
    events: EventConfig = Field(default_factory=EventConfig)
    notifications: NotificationConfig = Field(default_factory=NotificationConfig)
    storage: StorageConfig = Field(default_factory=StorageConfig)
    debug: DebugConfig = Field(default_factory=DebugConfig)


def _section(config: Mapping[str, Any], name: str) -> dict[str, Any]:
    value = config.get(name, {})
    if not isinstance(value, Mapping):
        raise TypeError(f"配置段 [{name}] 必须是 TOML table")
    return dict(value)


def load_nicknames(raw: str | None = None) -> tuple[str, ...]:
    """从 NoneBot 的 NICKNAME 环境变量读取有序名称列表。"""
    value = os.getenv("NICKNAME", "") if raw is None else raw
    value = value.strip()
    if not value:
        raise ValueError('必须在 .env 中配置至少一个非空 NICKNAME，例如 ["HyperBot"]')

    try:
        parsed = json.loads(value)
    except json.JSONDecodeError:
        parsed = value

    if isinstance(parsed, str):
        candidates = [parsed]
    elif isinstance(parsed, list):
        candidates = parsed
    else:
        raise ValueError('NICKNAME 必须是字符串或 JSON 字符串数组，例如 ["HyperBot"]')

    nicknames: list[str] = []
    for item in candidates:
        if not isinstance(item, str):
            raise ValueError("NICKNAME 数组中的每一项都必须是字符串")
        nickname = item.strip()
        if nickname and nickname not in nicknames:
            nicknames.append(nickname)
    if not nicknames:
        raise ValueError('必须在 .env 中配置至少一个非空 NICKNAME，例如 ["HyperBot"]')
    return tuple(nicknames)


def _validate_model_provider_sections(
    models: Mapping[str, Any],
    providers: Mapping[str, Any],
    keys: Mapping[str, Any],
) -> None:
    removed_model_fields = sorted(
        key
        for key in models
        if key.endswith(("_model_endpoint", "_model_use_responses_api"))
        or key in {"paint_base_url", "video_base_url"}
    )
    if removed_model_fields:
        raise ValueError(
            "[models] 不再接受 endpoint、base_url 或 use_responses_api，请配置到 [providers.<name>]: "
            + ", ".join(removed_model_fields)
        )
    removed_key_fields = sorted(
        key
        for key in keys
        if key
        in {
            "openai_api_key",
            "paint_api_key",
            "video_api_key",
            "google_api_key",
            "anthropic_api_key",
            "deepseek_api_key",
        }
    )
    if removed_key_fields:
        raise ValueError(
            "[key] 不再接受模型 API key，请配置到 [providers.<name>].api_key: " + ", ".join(removed_key_fields)
        )
    for name, raw_profile in providers.items():
        if not isinstance(raw_profile, Mapping):
            raise ValueError(f"[providers.{name}] 必须是供应商 table")
        if "capabilities" in raw_profile:
            raise ValueError(f"[providers.{name}] 不再接受 capabilities，请配置到对应模型")
        api_mode = raw_profile.get("api_mode")
        if api_mode is not None and (not isinstance(api_mode, str) or api_mode.strip().lower() not in API_MODES):
            raise ValueError(f"[providers.{name}].api_mode 无效: {api_mode!r}")
        removed = {"provider", "use_responses_api"} & raw_profile.keys()
        if removed:
            raise ValueError(
                f"[providers.{name}] 不再接受 {', '.join(sorted(removed))}，请使用 type 和 api_mode"
            )


def _validate_normalized_provider_protocols(provider_profiles: dict[str, dict[str, Any]]) -> None:
    for name, profile in provider_profiles.items():
        provider_type = str(profile.get("type", "")).strip().lower()
        api_mode = str(profile.get("api_mode", "")).strip().lower()
        profile["type"] = provider_type
        profile["api_mode"] = api_mode
        _, supported_modes = adapter_protocol(provider_type)
        if not supported_modes:
            raise ValueError(f"[providers.{name}].type 无效: {provider_type!r}")
        if api_mode not in supported_modes:
            raise ValueError(
                f"[providers.{name}] 的 type={provider_type!r} 不支持 api_mode={api_mode!r}"
            )


def _normalize_provider_profile(
    raw_profile: Mapping[str, Any],
    existing: Mapping[str, Any],
) -> dict[str, Any]:
    profile = dict(raw_profile)
    provider_type = str(profile.get("type", existing.get("type", ""))).strip().lower()
    profile["type"] = provider_type
    if "api_mode" not in profile:
        profile["api_mode"] = (
            existing["api_mode"]
            if existing and provider_type == existing.get("type")
            else adapter_protocol(provider_type)[0]
        )
    merged = {**existing, **profile}
    old_payload = merged.pop("signal_extra_body", None)
    new_payload = merged.get("decision_extra_body")
    if old_payload and new_payload and old_payload != new_payload:
        raise ValueError("provider 不得同时配置内容不同的 signal_extra_body 和 decision_extra_body")
    if not new_payload and old_payload is not None:
        merged["decision_extra_body"] = old_payload
    return merged


def _normalize_provider_profiles(providers: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    profiles = default_profiles()
    for name, raw_profile in providers.items():
        profiles[name] = _normalize_provider_profile(raw_profile, profiles.get(name, {}))
    _validate_normalized_provider_protocols(profiles)
    for name, profile in profiles.items():
        validate_profile_fields(name, profile)
    return profiles


def rename_model_reasoning_fields(models: MutableMapping[str, Any]) -> None:
    """Read earlier spellings while giving the current fields precedence."""
    for role in ("basic", "advanced"):
        old_key = f"{role}_model_reasoning_effort"
        key = f"{role}_reasoning_effort"
        if old_key in models:
            if key not in models:
                models[key] = models[old_key]
            del models[old_key]


def _model_toml_key(role: str, field: str) -> str:
    suffix = {"provider": "model_provider", "capabilities": "model_capabilities"}.get(field, field)
    return f"{role}_{suffix}"


def _normalize_models(models: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """Map current flat TOML model fields onto typed model roles."""
    model_fields = dict(models)
    rename_model_reasoning_fields(model_fields)
    for suffix in ("model", "model_provider", "model_capabilities"):
        old_key = f"signal_{suffix}"
        new_key = f"decision_{suffix}"
        if old_key in model_fields:
            if new_key in model_fields:
                raise ValueError(f"[models] 不得同时配置 {old_key} 和 {new_key}")
            model_fields[new_key] = model_fields.pop(old_key)

    defaults = ModelsConfig()
    normalized = {}
    known_fields = set()
    for role in ModelsConfig.model_fields:
        model = getattr(defaults, role)
        values = {}
        for field in type(model).model_fields:
            key = _model_toml_key(role, field)
            known_fields.add(key)
            values[field] = model_fields.get(key, getattr(model, field))
        normalized[role] = values
    unknown = model_fields.keys() - known_fields
    if unknown:
        raise ValueError("[models] 不支持的字段: " + ", ".join(sorted(unknown)))
    return normalized


def parse_config(config: Mapping[str, Any]) -> HyperBotSettings:
    """Validate the current configuration without converting older formats."""
    if not isinstance(config, Mapping):
        raise TypeError("配置根节点必须是 TOML table")
    version = config.get("config_version")
    if type(version) is not int or version != CONFIG_VERSION:
        raise ValueError(f"仅支持 config_version = {CONFIG_VERSION}，请按 env.toml.example 更新配置")

    retired_sections = {
        "information", "endpoint", "llm_endpoints", "function", "message", "database", "image_memory", "memory",
    } & config.keys()
    if retired_sections:
        raise ValueError("不支持的配置段，请按 env.toml.example 更新配置: " + ", ".join(sorted(retired_sections)))

    models = _section(config, "models")
    providers = _section(config, "providers")
    keys = _section(config, "key")
    _validate_model_provider_sections(models, providers, keys)
    normalized = {
        key: _section(config, key)
        for key in HyperBotSettings.model_fields
        if key not in {"config_version", "models", "providers", "keys"}
    }
    for key in (
        "answer_rubric_enabled",
        "answer_rubric_max_iterations",
        "laya_candidate_enabled",
        "laya_candidate_model",
        "laya_candidate_device",
        "laya_candidate_base_url",
        "laya_candidate_threshold",
        "laya_candidate_timeout_seconds",
    ):
        normalized["features"].pop(key, None)
    # Accept existing deployments without activating retired automation or its credentials.
    for key in ("atlas_enabled", "private_hook_secret", "private_python_image", "private_python_users"):
        normalized["agent"].pop(key, None)
    for key in ("group_topic_concurrency", "private_review_timeout_seconds", "private_review_input_tokens", "private_daily_request_limit"):
        normalized["limits"].pop(key, None)
    normalized["limits"].pop("agent_ptc_call_limit", None)
    # Old Token ceilings have no fixed USD equivalent. Preserve an explicit opt-out.
    limits = normalized["limits"]
    if limits.pop("qq_weekly_token_limit", None) == 0:
        limits.setdefault("qq_weekly_usd_limit", 0.0)
    normalized["sessions"].pop("shared_group_ids", None)
    normalized["sessions"].pop("observe_group_ids", None)
    normalized["agent"].pop("tool_long_text_forward_threshold", None)
    normalized["features"].setdefault("video_enabled", normalized["features"].get("paint_enabled", True))
    normalized["storage"].setdefault("media_ttl_days", normalized["storage"].get("image_ttl_days", 30))
    settings = HyperBotSettings.model_validate({
        **normalized,
        "config_version": version,
        "models": _normalize_models(models),
        "providers": _normalize_provider_profiles(providers),
        "keys": keys,
    })
    decision = settings.models.decision
    profile = settings.providers.get(decision.provider.strip() or infer_adapter(decision.model))
    if profile is not None and profile.native_decisions:
        validate_native_decisions(decision.model, profile.model_dump())
    return settings


def load_config(path: Path | None = None) -> dict[str, Any]:
    with (path or config_path()).open("rb") as file:
        return tomllib.load(file)


def _provider_profiles(settings: HyperBotSettings) -> dict[str, dict[str, Any]]:
    profiles: dict[str, dict[str, Any]] = {}
    for name, profile in settings.providers.items():
        profiles[name] = profile.model_dump()
    return profiles


@dataclass(frozen=True, slots=True, kw_only=True, repr=False)
class RuntimeConfig:
    """A validated snapshot for one application instance. Never mutated on reload."""

    _settings: HyperBotSettings
    HARNESS: HarnessConfig
    worker_config: SecretStr
    SPEECH_RECOGNITION: SpeechRecognitionConfig
    SPEECH_SYNTHESIS: SpeechSynthesisConfig

    BOT_NAME: str
    BOT_NICKNAMES: tuple[str, ...]
    SYSTEM_PROMPT: str

    BASIC_MODEL: str
    BASIC_MODEL_PROVIDER: str
    BASIC_MODEL_CAPABILITIES: tuple[str, ...]
    BASIC_REASONING_EFFORT: str
    DECISION_MODEL: str
    DECISION_MODEL_PROVIDER: str
    DECISION_MODEL_CAPABILITIES: tuple[str, ...]
    ADVAN_MODEL: str
    ADVAN_MODEL_PROVIDER: str
    ADVAN_MODEL_CAPABILITIES: tuple[str, ...]
    ADVANCED_REASONING_EFFORT: str
    DAILY_NEWS_MODEL: str
    DAILY_NEWS_MODEL_PROVIDER: str
    DAILY_NEWS_MODEL_CAPABILITIES: tuple[str, ...]
    PAINT_MODEL: str
    PAINT_MODEL_PROVIDER: str
    PAINT_SIZE: str
    PAINT_QUALITY: str
    VIDEO_MODEL: str
    VIDEO_MODEL_PROVIDER: str
    VIDEO_SIZE: str
    VIDEO_SECONDS: str
    _LLM_PROVIDERS: dict[str, dict[str, Any]]

    NASA_API_KEY: SecretStr
    GITHUB_PAT: SecretStr

    AGENT_MODULE_ENABLED: bool
    MESSAGE_IMAGE_TEXT_THRESHOLD: int
    PAINT_MODULE_ENABLED: bool
    VIDEO_MODULE_ENABLED: bool
    QQ_TEXT_CANARY_ENABLED: bool
    AGENT_CAPABILITY: str
    MESSAGE_MEDIA_FAKE_IP_FALLBACK: bool
    AGENT_WHITELIST_MODE: bool
    AGENT_WHITELIST_PERSON_LIST: tuple[int | str, ...]
    AGENT_WHITELIST_GROUP_LIST: tuple[int | str, ...]
    AGENT_BLACKLIST_PERSON_LIST: tuple[int | str, ...]
    AGENT_BLACKLIST_GROUP_LIST: tuple[int | str, ...]
    AGENT_AUTO_REPLY_WHITELIST_MODE: bool
    AGENT_AUTO_REPLY_WHITELIST_GROUP_LIST: tuple[int | str, ...]
    AGENT_AUTO_REPLY_BLACKLIST_GROUP_LIST: tuple[int | str, ...]
    PAINT_WHITELIST_MODE: bool
    PAINT_WHITELIST_PERSON_LIST: tuple[int | str, ...]
    PAINT_WHITELIST_GROUP_LIST: tuple[int | str, ...]
    PAINT_BLACKLIST_PERSON_LIST: tuple[int | str, ...]
    PAINT_BLACKLIST_GROUP_LIST: tuple[int | str, ...]

    PAINT_RATE_LIMIT_MAX_REQUESTS: int
    PAINT_RATE_LIMIT_WINDOW_SECONDS: int
    VIDEO_RATE_LIMIT_MAX_REQUESTS: int
    VIDEO_RATE_LIMIT_WINDOW_SECONDS: int
    VIDEO_POLL_INTERVAL_SECONDS: int
    VIDEO_POLL_TIMEOUT_SECONDS: int
    AGENT_LLM_TIMEOUT_SECONDS: int
    AGENT_JOB_TIMEOUT_SECONDS: int
    AGENT_MODEL_CALL_LIMIT: int
    AGENT_MODEL_ATTEMPT_LIMIT: int
    _AGENT_TOOL_BUDGETS: dict[str, int]
    AGENT_TOOL_CALL_LIMIT: int
    PRIVATE_QUEUE_TIMEOUT_SECONDS: int
    PRIVATE_MODEL_RETRY_RESERVE: int
    GROUP_MODEL_RETRY_RESERVE: int
    QQ_WEEKLY_USD_LIMIT: float
    _MODEL_RATES: dict[str, ModelRates]
    PRIVATE_TASK_PERSISTENCE: bool
    GROUP_TASK_PERSISTENCE: bool
    PRIVATE_RUN_TOKEN_LIMIT: int
    PRIVATE_RUN_USD_LIMIT: float
    SESSIONS: SessionConfig
    SEARCH: SearchConfig
    DOCUMENT_PARSING: DocumentParsingConfig

    TEST_GROUP_ID: tuple[int | str, ...]
    ANNOUNCE_GROUP_ID: tuple[int | str, ...]
    APOD_GROUP_ID: tuple[int | str, ...]
    EARTH_NOW_GROUP_ID: tuple[int | str, ...]
    NEWS_SUMMARY_GROUP_ID: tuple[int | str, ...]
    EARTHQUAKE_GROUP_ID: tuple[int | str, ...]
    NRC_MERCHANT_GROUP_ID: tuple[int | str, ...]

    QUERY_MESSAGE_NUMBERS: int
    IMAGE_ENABLED: bool
    IMAGE_TTL_DAYS: int
    MEDIA_TTL_DAYS: int
    MAX_INLINE_IMAGES: int
    MAX_INLINE_MEDIA_BYTES: int
    IMAGE_AUTO_CLEANUP: bool
    AGENT_DEBUG_MODE: bool


    REVISION: int

    @property
    def settings(self) -> HyperBotSettings:
        return deepcopy(self._settings)

    @property
    def LLM_PROVIDERS(self) -> dict[str, dict[str, Any]]:
        return deepcopy(self._LLM_PROVIDERS)

    @property
    def AGENT_TOOL_BUDGETS(self) -> dict[str, int]:
        return deepcopy(self._AGENT_TOOL_BUDGETS)

    @property
    def MODEL_RATES(self) -> dict[str, ModelRates]:
        return deepcopy(self._MODEL_RATES)

    @classmethod
    def from_mapping(cls, config: Mapping[str, Any], *, nickname: str | None = None,
                     revision: int | None = None) -> RuntimeConfig:
        settings = parse_config(config)
        nicknames = (settings.bot.name.strip(),) if settings.bot.name.strip() else load_nicknames(nickname)
        model = settings.models
        keys = settings.keys
        providers = _provider_profiles(settings)
        # The SDK supplies a trimmed subprocess environment. Only model-side sections cross it.
        projected = {key: config[key] for key in (
            "config_version", "bot", "models", "providers", "search", "speech_synthesis",
            "paint_policy", "limits", "sessions", "storage",
        ) if key in config}
        projected["bot"] = {**config.get("bot", {}), "name": nicknames[0]}
        projected["key"] = {"nasa_api_key": settings.keys.nasa_api_key.get_secret_value()}
        projected["agent"] = settings.agent.model_dump(mode="json")
        projected["features"] = {"paint_enabled": settings.features.paint_enabled,
                                 "video_enabled": settings.features.video_enabled}
        values: dict[str, Any] = {
            "HARNESS": settings.harness,
            "worker_config": SecretStr(json.dumps(projected, ensure_ascii=False)),
            "SESSIONS": settings.sessions,
            "SEARCH": settings.search,
            "DOCUMENT_PARSING": settings.document_parsing,
            "BOT_NAME": nicknames[0],
            "BOT_NICKNAMES": list(nicknames),
            "SYSTEM_PROMPT": settings.bot.system_prompt,
            "BASIC_MODEL": model.basic.model,
            "BASIC_MODEL_PROVIDER": model.basic.provider,
            "BASIC_MODEL_CAPABILITIES": list(model.basic.capabilities),
            "BASIC_REASONING_EFFORT": model.basic.reasoning_effort.strip(),
            "DECISION_MODEL": model.decision.model,
            "DECISION_MODEL_PROVIDER": model.decision.provider,
            "DECISION_MODEL_CAPABILITIES": list(model.decision.capabilities),
            "ADVAN_MODEL": model.advanced.model,
            "ADVAN_MODEL_PROVIDER": model.advanced.provider,
            "ADVAN_MODEL_CAPABILITIES": list(model.advanced.capabilities),
            "ADVANCED_REASONING_EFFORT": model.advanced.reasoning_effort.strip(),
            "DAILY_NEWS_MODEL": model.daily_news.model,
            "DAILY_NEWS_MODEL_PROVIDER": model.daily_news.provider,
            "DAILY_NEWS_MODEL_CAPABILITIES": list(model.daily_news.capabilities),
            "PAINT_MODEL": model.paint.model,
            "PAINT_MODEL_PROVIDER": model.paint.provider,
            "PAINT_SIZE": model.paint.size,
            "PAINT_QUALITY": model.paint.quality,
            "VIDEO_MODEL": model.video.model,
            "VIDEO_MODEL_PROVIDER": model.video.provider,
            "VIDEO_SIZE": model.video.size,
            "VIDEO_SECONDS": model.video.seconds,
            "LLM_PROVIDERS": providers,
            "NASA_API_KEY": keys.nasa_api_key,
            "GITHUB_PAT": keys.github_pat,
            "AGENT_MODULE_ENABLED": settings.features.agent_enabled,
            "PAINT_MODULE_ENABLED": settings.features.paint_enabled,
            "VIDEO_MODULE_ENABLED": settings.features.video_enabled,
            "QQ_TEXT_CANARY_ENABLED": settings.features.qq_text_canary_enabled,
            "AGENT_CAPABILITY": model.advanced.reasoning_effort.strip() or settings.agent.reasoning_effort,
            "MESSAGE_IMAGE_TEXT_THRESHOLD": settings.agent.message_image_text_threshold,
            "MESSAGE_MEDIA_FAKE_IP_FALLBACK": settings.agent.message_media_fake_ip_fallback,
            "SPEECH_RECOGNITION": settings.speech_recognition,
            "SPEECH_SYNTHESIS": settings.speech_synthesis,
            "AGENT_WHITELIST_MODE": settings.agent_policy.whitelist_mode,
            "AGENT_WHITELIST_PERSON_LIST": list(settings.agent_policy.whitelist_person_list),
            "AGENT_WHITELIST_GROUP_LIST": list(settings.agent_policy.whitelist_group_list),
            "AGENT_BLACKLIST_PERSON_LIST": list(settings.agent_policy.blacklist_person_list),
            "AGENT_BLACKLIST_GROUP_LIST": list(settings.agent_policy.blacklist_group_list),
            "AGENT_AUTO_REPLY_WHITELIST_MODE": settings.auto_reply_policy.whitelist_mode,
            "AGENT_AUTO_REPLY_WHITELIST_GROUP_LIST": list(settings.auto_reply_policy.whitelist_group_list),
            "AGENT_AUTO_REPLY_BLACKLIST_GROUP_LIST": list(settings.auto_reply_policy.blacklist_group_list),
            "PAINT_WHITELIST_MODE": settings.paint_policy.whitelist_mode,
            "PAINT_WHITELIST_PERSON_LIST": list(settings.paint_policy.whitelist_person_list),
            "PAINT_WHITELIST_GROUP_LIST": list(settings.paint_policy.whitelist_group_list),
            "PAINT_BLACKLIST_PERSON_LIST": list(settings.paint_policy.blacklist_person_list),
            "PAINT_BLACKLIST_GROUP_LIST": list(settings.paint_policy.blacklist_group_list),
            "ANNOUNCE_GROUP_ID": list(settings.notifications.announce_group_id),
            "APOD_GROUP_ID": list(settings.notifications.apod_group_id),
            "EARTH_NOW_GROUP_ID": list(settings.notifications.earth_now_group_id),
            "NEWS_SUMMARY_GROUP_ID": list(settings.notifications.news_summary_group_id),
            "EARTHQUAKE_GROUP_ID": list(settings.notifications.earthquake_group_id),
            "NRC_MERCHANT_GROUP_ID": list(settings.notifications.nrc_merchant_group_id),
            "TEST_GROUP_ID": list(settings.notifications.test_group_id),
            "QUERY_MESSAGE_NUMBERS": settings.storage.query_message_numbers,
            "IMAGE_ENABLED": settings.storage.image_enabled,
            "IMAGE_TTL_DAYS": settings.storage.image_ttl_days,
            "MEDIA_TTL_DAYS": settings.storage.media_ttl_days,
            "MAX_INLINE_IMAGES": settings.storage.max_inline_images,
            "MAX_INLINE_MEDIA_BYTES": settings.storage.max_inline_media_bytes,
            "IMAGE_AUTO_CLEANUP": settings.storage.image_auto_cleanup,
            "AGENT_DEBUG_MODE": settings.debug.agent_debug_mode,
        }
        for field in LimitConfig.model_fields:
            values[field.upper()] = getattr(settings.limits, field)

        for key, value in values.items():
            if isinstance(value, list):
                values[key] = tuple(value)
        for key in ("LLM_PROVIDERS", "AGENT_TOOL_BUDGETS", "MODEL_RATES"):
            values["_" + key] = values.pop(key)
        return cls(_settings=settings, REVISION=uuid4().int if revision is None else revision, **values)

    def updated(self, config: Mapping[str, Any]) -> RuntimeConfig:
        return type(self).from_mapping(config, nickname=json.dumps(self.BOT_NICKNAMES), revision=self.REVISION + 1)

    @classmethod
    def load(cls, path: Path | None = None) -> RuntimeConfig:
        # Read .env without writing process-wide credentials or changing os.environ.
        env = {} if os.getenv("PYTHON_DOTENV_DISABLED") else dotenv.dotenv_values(Path.cwd() / ".env")
        source = path or Path(os.getenv("HYPERBOT_CONFIG") or env.get("HYPERBOT_CONFIG") or "env.toml")
        return cls.from_mapping(load_config(source), nickname=os.getenv("NICKNAME") or env.get("NICKNAME"))


# Only the binding is shared. Each async context owns its selection, never a process default.
_selected = ContextVar[RuntimeConfig | None]("runtime_config", default=None)


@contextmanager
def config_scope(config: RuntimeConfig):
    """Bind a snapshot for SDK callbacks and child tasks and always restore the caller."""
    token = _selected.set(config)
    try:
        yield config
    finally:
        _selected.reset(token)


def config_context(config: RuntimeConfig) -> Context:
    """Start a background connection with settings but no caller permissions."""
    context = Context()
    context.run(_selected.set, config)
    return context


def current_config() -> RuntimeConfig:
    value = _selected.get()
    if value is None:
        # Standalone Python entry points have no framework lifespan.
        value = RuntimeConfig.load()
        _selected.set(value)
    return value


def get_provider_profile(name: str, *, config: RuntimeConfig | None = None) -> dict[str, Any]:
    profile = (config or current_config()).LLM_PROVIDERS.get(name)
    if profile is None:
        raise ValueError(f"未知 provider profile: {name!r}")
    if not isinstance(profile, dict):
        raise ValueError(f"provider profile 必须是表格: {name!r}")
    return deepcopy(profile)
