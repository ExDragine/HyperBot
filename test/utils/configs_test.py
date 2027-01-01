# ruff: noqa: S101, S105

import tomllib
from copy import deepcopy
from pathlib import Path

import pytest
from pydantic import ValidationError


def test_agent_runtime_defaults_to_native_and_rejects_typos():
    from core.infrastructure.configs import parse_config

    assert parse_config({"config_version": 2}).agent.runtime == "pydantic_ai"
    assert parse_config({"config_version": 2, "agent": {"runtime": "pydantic_ai"}}).agent.runtime == "pydantic_ai"
    with pytest.raises(ValidationError, match="runtime"):
        parse_config({"config_version": 2, "agent": {"runtime": "deepagents"}})
    with pytest.raises(ValidationError, match="runtime"):
        parse_config({"config_version": 2, "agent": {"runtime": "pyndatic"}})


def test_removed_dashboard_settings_do_not_survive_in_runtime_config():
    from core.infrastructure.configs import parse_config
    from test.configuration import overrides

    config = {"config_version": 2, "dashboard": {"password": "unused", "jwt_secret": "retired"}}
    settings = parse_config(config)
    assert "dashboard" not in settings.model_dump()
    assert not any(key.startswith("DASHBOARD_") for key in vars(overrides()))
    assert config["dashboard"]["jwt_secret"] == "retired"


def test_retired_settings_are_ignored_without_mutating_existing_config():
    from core.infrastructure.configs import parse_config
    from test.configuration import overrides

    retired = {
        "agent": {
            "atlas_enabled": True,
            "private_hook_secret": "retired",
            "private_python_image": "unused",
            "private_python_users": [1],
            "tool_long_text_forward_threshold": 500,
        },
        "features": {"answer_rubric_enabled": True, "answer_rubric_max_iterations": 2},
        "limits": {
            "agent_ptc_call_limit": 20,
            "group_topic_concurrency": 2,
            "private_review_timeout_seconds": 1,
            "private_review_input_tokens": 1024,
            "private_daily_request_limit": 20,
        },
    }
    config = {"config_version": 2, **deepcopy(retired)}
    config["agent"]["message_image_text_threshold"] = 800
    config["limits"]["agent_tool_call_limit"] = 17
    original = deepcopy(config)
    settings = parse_config(config)
    assert config == original
    assert settings.agent.runtime == "pydantic_ai"
    assert settings.agent.message_image_text_threshold == 800
    assert settings.limits.agent_tool_call_limit == 17
    for section, fields in retired.items():
        parsed = getattr(settings, section)
        assert fields.keys().isdisjoint(parsed.model_dump())
        for key in fields:
            assert not hasattr(parsed, key)
            assert not hasattr(overrides(), key.upper())


@pytest.mark.parametrize("section", ["features", "limits", "agent"])
def test_unknown_config_fields_remain_strict(section):
    from core.infrastructure.configs import parse_config

    with pytest.raises(ValidationError, match="extra_forbidden"):
        parse_config({"config_version": 2, section: {"unknown_setting": True}})


def test_env_config_defaults(monkeypatch):
    from test.configuration import overrides

    monkeypatch.setenv("ZENMUX_API_KEY", "unused-old-key")
    overrides().reload({"config_version": 2})
    assert overrides().settings.config_version == 2
    assert overrides().BASIC_MODEL_PROVIDER == ""
    assert overrides().BASIC_MODEL_CAPABILITIES == []
    assert overrides().BASIC_REASONING_EFFORT == ""
    assert overrides().ADVAN_MODEL_PROVIDER == ""
    assert overrides().AGENT_CAPABILITY == "medium"
    assert overrides().DECISION_MODEL == "deepseek-flash"
    assert overrides().DECISION_MODEL_PROVIDER == "deepseek"
    assert overrides().DECISION_MODEL_CAPABILITIES == ["text"]
    assert overrides().DECISION_MODEL == "deepseek-flash"
    assert overrides().DECISION_MODEL_PROVIDER == "deepseek"
    assert overrides().DECISION_MODEL_CAPABILITIES == ["text"]
    assert overrides().DAILY_NEWS_MODEL_PROVIDER == "deepseek_responses"
    assert overrides().LLM_PROVIDERS["openai"]["api_mode"] == "responses"
    assert overrides().LLM_PROVIDERS["deepseek"]["type"] == "deepseek"
    assert overrides().LLM_PROVIDERS["deepseek_responses"]["type"] == "openai"
    assert overrides().LLM_PROVIDERS["deepseek_responses"]["base_url"] == "https://api.deepseek.com"
    assert overrides().LLM_PROVIDERS["deepseek_anthropic"]["api_mode"] == "messages"
    assert overrides().PAINT_MODEL_PROVIDER == overrides().VIDEO_MODEL_PROVIDER == "openai"
    assert overrides().LLM_PROVIDERS["openai"]["api_key"] == ""
    assert "paint" not in overrides().LLM_PROVIDERS
    assert "video" not in overrides().LLM_PROVIDERS
    assert overrides().VIDEO_MODEL == ""
    assert overrides().PAINT_SIZE == "auto"
    assert overrides().PAINT_QUALITY == "auto"
    assert overrides().VIDEO_SIZE == "1280x720"
    assert overrides().VIDEO_SECONDS == "8"
    assert overrides().VIDEO_RATE_LIMIT_MAX_REQUESTS == 1
    assert overrides().MEDIA_TTL_DAYS == overrides().IMAGE_TTL_DAYS == 30
    assert overrides().MAX_INLINE_IMAGES == 4
    assert overrides().MAX_INLINE_MEDIA_BYTES == 20 * 1024 * 1024
    assert overrides().QQ_TEXT_CANARY_ENABLED is False
    assert overrides().AGENT_AUTO_REPLY_WHITELIST_MODE is False
    assert overrides().MESSAGE_IMAGE_TEXT_THRESHOLD == 500
    assert overrides().MESSAGE_MEDIA_FAKE_IP_FALLBACK is True


def test_media_fake_ip_fallback_can_be_disabled():
    from test.configuration import overrides

    overrides().reload({"config_version": 2, "agent": {"message_media_fake_ip_fallback": False}})
    assert overrides().MESSAGE_MEDIA_FAKE_IP_FALLBACK is False


def test_search_defaults_reload_and_validation():
    from core.infrastructure.configs import parse_config
    from test.configuration import overrides

    overrides().reload({"config_version": 2})
    assert overrides().SEARCH.enabled and overrides().SEARCH.provider == "deepseek_responses"
    assert overrides().SEARCH.base_url == "https://api.deepseek.com"
    overrides().reload({"config_version": 2, "search": {"provider": "custom", "content_preview_chars": 1000}})
    assert overrides().SEARCH.provider == "custom" and overrides().SEARCH.content_preview_chars == 1000
    for patch in [{"timeout_seconds": 0}, {"max_content_chars": 0}, {"provider": ""}, {"unknown": True}]:
        with pytest.raises(ValidationError):
            parse_config({"config_version": 2, "search": patch})


def test_message_image_threshold_reloads_and_rejects_invalid_lengths():
    from core.infrastructure.configs import parse_config
    from test.configuration import overrides

    overrides().reload({"config_version": 2, "agent": {"message_image_text_threshold": 2000}})
    assert overrides().MESSAGE_IMAGE_TEXT_THRESHOLD == 2000
    for value in (0, -1):
        with pytest.raises(ValidationError):
            parse_config({"config_version": 2, "agent": {"message_image_text_threshold": value}})


def test_env_config_reload_updates_runtime_sections():
    from test.configuration import overrides

    before = overrides().REVISION
    overrides().reload({
        "config_version": 2,
        "auto_reply_policy": {
            "whitelist_mode": True,
            "whitelist_group_list": [1001],
            "blacklist_group_list": [1002],
        },
        "storage": {"image_enabled": False, "image_ttl_days": 9, "image_auto_cleanup": False},
        "features": {"qq_text_canary_enabled": True},
        "models": {"signal_model_provider": "deepseek_responses"},
    })
    assert overrides().REVISION - before == 1
    assert overrides().IMAGE_ENABLED is False
    assert overrides().MEDIA_TTL_DAYS == overrides().IMAGE_TTL_DAYS == 9
    assert overrides().IMAGE_AUTO_CLEANUP is False
    assert overrides().QQ_TEXT_CANARY_ENABLED is True
    assert overrides().AGENT_AUTO_REPLY_WHITELIST_MODE is True
    assert overrides().AGENT_AUTO_REPLY_WHITELIST_GROUP_LIST == [1001]
    assert overrides().AGENT_AUTO_REPLY_BLACKLIST_GROUP_LIST == [1002]
    assert overrides().DECISION_MODEL_PROVIDER == "deepseek_responses"

    overrides().reload({"config_version": 2})
    assert overrides().AGENT_AUTO_REPLY_WHITELIST_MODE is False
    assert overrides().AGENT_AUTO_REPLY_WHITELIST_GROUP_LIST == []
    assert overrides().AGENT_AUTO_REPLY_BLACKLIST_GROUP_LIST == []
    assert overrides().DECISION_MODEL_PROVIDER == "deepseek"
    assert overrides().QQ_TEXT_CANARY_ENABLED is False


def test_removed_laya_settings_are_ignored_in_existing_config():
    from core.infrastructure.configs import parse_config

    current = {"config_version": 2, "features": {"agent_enabled": False}}
    legacy = {
        **current,
        "features": {
            **current["features"],
            "laya_candidate_enabled": True,
            "laya_candidate_model": "multilingual",
            "laya_candidate_device": "cpu",
            "laya_candidate_base_url": "https://example.com",
            "laya_candidate_threshold": 0.2,
            "laya_candidate_timeout_seconds": 3,
        },
    }
    assert parse_config(legacy) == parse_config(current)


def test_decision_model_fields_are_canonical():
    from test.configuration import overrides

    overrides().reload(
        {
            "config_version": 2,
            "models": {
                "decision_model": "decision-v1",
                "decision_model_provider": "decision-provider",
                "decision_model_capabilities": ["text"],
            },
            "providers": {
                "decision-provider": {
                    "type": "openai",
                    "api_mode": "chat_completions",
                    "decision_extra_body": {"thinking": {"type": "disabled"}},
                }
            },
        }
    )

    assert overrides().DECISION_MODEL == "decision-v1"
    assert overrides().DECISION_MODEL_PROVIDER == "decision-provider"
    assert overrides().LLM_PROVIDERS["decision-provider"]["decision_extra_body"] == {
        "thinking": {"type": "disabled"}
    }


def test_media_models_use_explicit_profiles():
    from test.configuration import overrides

    overrides().reload({
        "config_version": 2,
        "models": {
            "paint_model": "paint",
            "paint_model_provider": "images",
            "paint_size": "2048x1152",
            "video_model": "custom-video",
            "video_model_provider": "videos",
        },
        "providers": {
            "images": {"type": "openai", "base_url": "https://paint.example.com", "api_key": "sk-paint"},
            "videos": {"type": "openai", "base_url": "https://video.example.com", "api_key": "sk-video"},
        },
        "features": {"video_enabled": False},
        "limits": {"video_rate_limit_max_requests": 2, "agent_llm_timeout_seconds": 1234},
    })
    assert overrides().PAINT_SIZE == "2048x1152"
    assert overrides().PAINT_MODEL_PROVIDER == "images"
    assert overrides().LLM_PROVIDERS["images"]["api_key"] == "sk-paint"
    assert overrides().LLM_PROVIDERS["images"]["api_mode"] == "chat_completions"
    assert overrides().VIDEO_MODEL == "custom-video"
    assert overrides().VIDEO_MODEL_PROVIDER == "videos"
    assert overrides().LLM_PROVIDERS["videos"]["base_url"] == "https://video.example.com"
    assert overrides().VIDEO_MODULE_ENABLED is False
    assert overrides().VIDEO_RATE_LIMIT_MAX_REQUESTS == 2
    assert overrides().AGENT_LLM_TIMEOUT_SECONDS == 1234


@pytest.mark.parametrize("version", [None, 1, 3, True, "2"])
def test_config_requires_current_version(version):
    from core.infrastructure.configs import parse_config

    config = {} if version is None else {"config_version": version}
    with pytest.raises(ValueError, match="仅支持 config_version = 2"):
        parse_config(config)


@pytest.mark.parametrize("section", [
    "information", "endpoint", "llm_endpoints", "function", "message", "database", "image_memory", "memory",
])
def test_retired_config_sections_are_rejected_without_runtime_changes(section):
    from test.configuration import overrides

    before = overrides().settings, overrides().REVISION
    config = {"config_version": 2, section: {}, "features": {"agent_enabled": False}}
    with pytest.raises(ValueError, match="不支持的配置段"):
        overrides().reload(config)
    assert (overrides().settings, overrides().REVISION) == before
    assert config[section] == {}


@pytest.mark.parametrize("profile", [
    {"type": "deepseek_responses"},
    {"provider": "openai"},
    {"type": "openai", "use_responses_api": True},
    {"type": "openai", "api_mode": "responses", "use_responses_api": True},
    {"type": "deepseek", "use_responses_api": True},
])
def test_retired_provider_fields_are_rejected(profile):
    from core.infrastructure.configs import parse_config

    with pytest.raises(ValueError):
        parse_config({"config_version": 2, "providers": {"retired": profile}})


@pytest.mark.parametrize("fields", [
    {"paint_image_size": "2K"},
    {"paint_aspect_ratio": "16:9"},
    {"basic_model_use_responses_api": True},
])
def test_retired_model_fields_are_rejected(fields):
    from core.infrastructure.configs import parse_config

    with pytest.raises(ValueError):
        parse_config({"config_version": 2, "models": fields})


def test_v2_config_loads_new_sections_and_keeps_keys_in_toml(monkeypatch):
    from test.configuration import overrides

    monkeypatch.setenv("NICKNAME", '["EnvBot", "小助手", "EnvBot", ""]')
    overrides().reload(
        {
            "config_version": 2,
            "bot": {"system_prompt": "你是 {name}"},
            "models": {
                "basic_model": "gpt-5-mini",
                "basic_model_provider": "openai_chat",
                "signal_model": "gpt-5-nano",
                "signal_model_provider": "openai",
                "advanced_model": "gpt-5.4",
                "advanced_model_provider": "openai",
                "advanced_model_capabilities": ["text", "vision"],
                "daily_news_model": "deepseek-v4-pro",
                "daily_news_model_provider": "deepseek_responses",
                "daily_news_model_capabilities": ["text"],
                "paint_model": "gpt-image-1.5",
                "paint_model_provider": "openai",
                "paint_size": "1536x1024",
                "paint_quality": "high",
                "video_model": "sora-2",
                "video_model_provider": "openai",
                "video_size": "1280x720",
                "video_seconds": "12",
            },
            "providers": {
                "openai": {
                    "type": "openai",
                    "api_mode": "responses",
                    "native_web_search": True,
                    "base_url": "https://api.example.com/v1",
                    "api_key": "sk-v2",
                },
                "openai_chat": {
                    "type": "openai",
                    "api_mode": "chat_completions",
                    "base_url": "https://chat.example.com/v1",
                    "api_key": "sk-chat",
                    "signal_extra_body": {"thinking": {"type": "disabled"}},
                },
                "google": {"type": "google", "base_url": "", "api_key": "google-v2"},
            },
            "key": {"nasa_api_key": "nasa-v2"},
            "features": {"agent_enabled": True, "paint_enabled": False, "video_enabled": False},
            "agent": {"reasoning_effort": "high"},
            "agent_policy": {"blacklist_group_list": [1001]},
            "auto_reply_policy": {"whitelist_mode": True, "whitelist_group_list": [1002]},
            "limits": {"agent_llm_timeout_seconds": 120},
            "notifications": {"earth_now_group_id": [1003]},
            "storage": {"query_message_numbers": 20, "image_enabled": False},
        }
    )

    assert overrides().BOT_NAME == "EnvBot"
    assert overrides().BOT_NICKNAMES == ["EnvBot", "小助手"]
    assert overrides().SYSTEM_PROMPT == "你是 {name}"
    assert overrides().BASIC_MODEL == "gpt-5-mini"
    assert overrides().BASIC_MODEL_PROVIDER == "openai_chat"
    assert overrides().DECISION_MODEL == "gpt-5-nano"
    assert overrides().DECISION_MODEL_PROVIDER == "openai"
    assert overrides().ADVAN_MODEL == "gpt-5.4"
    assert overrides().ADVAN_MODEL_CAPABILITIES == ["text", "vision"]
    assert overrides().DAILY_NEWS_MODEL == "deepseek-v4-pro"
    assert overrides().DAILY_NEWS_MODEL_PROVIDER == "deepseek_responses"
    assert overrides().LLM_PROVIDERS["openai_chat"]["api_mode"] == "chat_completions"
    assert overrides().LLM_PROVIDERS["openai"]["api_mode"] == "responses"
    assert overrides().LLM_PROVIDERS["openai"]["native_web_search"] is True
    assert overrides().LLM_PROVIDERS["openai"]["api_key"] == "sk-v2"
    assert "signal_extra_body" not in overrides().LLM_PROVIDERS["openai_chat"]
    assert overrides().LLM_PROVIDERS["openai_chat"]["decision_extra_body"] == {"thinking": {"type": "disabled"}}
    assert overrides().PAINT_MODEL_PROVIDER == "openai"
    assert overrides().PAINT_SIZE == "1536x1024"
    assert overrides().PAINT_QUALITY == "high"
    assert overrides().VIDEO_MODEL_PROVIDER == "openai"
    assert overrides().VIDEO_SIZE == "1280x720"
    assert overrides().VIDEO_SECONDS == "12"
    assert overrides().AGENT_CAPABILITY == "high"
    assert overrides().AGENT_BLACKLIST_GROUP_LIST == [1001]
    assert overrides().AGENT_AUTO_REPLY_WHITELIST_GROUP_LIST == [1002]
    assert overrides().AGENT_LLM_TIMEOUT_SECONDS == 120
    assert overrides().EARTH_NOW_GROUP_ID == [1003]
    assert overrides().QUERY_MESSAGE_NUMBERS == 20
    assert overrides().IMAGE_ENABLED is False


def test_model_reasoning_efforts_are_independent_on_reload():
    from test.configuration import overrides

    config = {
        "config_version": 2,
        "agent": {"reasoning_effort": "high"},
        "models": {"advanced_reasoning_effort": "xhigh", "basic_reasoning_effort": "low"},
    }
    overrides().reload(config)
    assert overrides().AGENT_CAPABILITY == "xhigh"
    assert overrides().ADVANCED_REASONING_EFFORT == "xhigh"
    assert overrides().BASIC_REASONING_EFFORT == "low"

    overrides().reload({**config, "models": {"advanced_reasoning_effort": ""}})
    assert overrides().AGENT_CAPABILITY == "high"
    assert overrides().BASIC_REASONING_EFFORT == ""


def test_model_reasoning_effort_names_keep_earlier_configs_readable():
    from core.infrastructure.configs import parse_config

    settings = parse_config({"config_version": 2, "models": {
        "advanced_model_reasoning_effort": "high",
        "basic_model_reasoning_effort": "low",
        "basic_reasoning_effort": "",
    }})

    assert settings.models.advanced.reasoning_effort == "high"
    assert settings.models.basic.reasoning_effort == ""


def test_reload_validation_is_atomic():
    from test.configuration import overrides

    before = (overrides().BOT_NAME, overrides().AGENT_LLM_TIMEOUT_SECONDS)
    with pytest.raises(ValidationError):
        overrides().reload(
            {
                "config_version": 2,
                "bot": {"system_prompt": "ShouldNotApply"},
                "limits": {"agent_llm_timeout_seconds": 0},
            }
        )

    after = (overrides().BOT_NAME, overrides().AGENT_LLM_TIMEOUT_SECONDS)
    assert after == before


def test_env_toml_example_is_valid_v2_config():
    from core.infrastructure.configs import parse_config

    example_path = Path(__file__).resolve().parents[2] / "env.toml.example"
    with example_path.open("rb") as file:
        settings = parse_config(tomllib.load(file))

    assert settings.config_version == 2
    assert settings.providers["openai"].api_mode == "responses"
    assert settings.providers["deepseek"].type == "deepseek"
    assert settings.providers["deepseek"].api_mode == "chat_completions"
    assert settings.providers["deepseek_responses"].type == "openai"
    assert settings.providers["deepseek_responses"].base_url == "https://api.deepseek.com"
    assert settings.providers["deepseek_responses"].api_mode == "responses"
    assert settings.providers["deepseek_anthropic"].type == "anthropic"
    assert settings.providers["deepseek_anthropic"].api_mode == "messages"
    assert settings.models.advanced.provider == ""
    assert settings.models.daily_news.model == "deepseek-flash"
    assert settings.models.daily_news.provider == "deepseek_responses"
    assert settings.models.paint.provider == "openai"
    assert settings.models.paint.model == "gpt-image-2.6-flare"
    assert settings.models.paint.size == "auto"
    assert settings.models.video.provider == "openai"
    assert settings.models.video.model == ""


@pytest.mark.parametrize(
    "config, message",
    [
        (
            {"config_version": 2, "models": {"basic_model_endpoint": "openrouter"}},
            "不再接受 endpoint",
        ),
        (
            {
                "config_version": 2,
                "providers": {"openai": {"type": "openai", "capabilities": ["text"]}},
            },
            "不再接受 capabilities",
        ),
        (
            {"config_version": 2, "models": {"paint_base_url": "https://example.com"}},
            "不再接受 endpoint、base_url",
        ),
        (
            {"config_version": 2, "key": {"openai_api_key": "sk-old"}},
            "不再接受模型 API key",
        ),
        (
            {
                "config_version": 2,
                "providers": {"deepseek": {"type": "deepseek", "api_mode": "responses"}},
            },
            "不支持 api_mode='responses'",
        ),
        (
            {
                "config_version": 2,
                "providers": {
                    "anthropic_chat": {"type": "anthropic", "api_mode": "chat_completions"}
                },
            },
            "不支持 api_mode='chat_completions'",
        ),
        (
            {
                "config_version": 2,
                "providers": {
                    "conflict": {
                        "type": "openai",
                        "api_mode": "responses",
                        "use_responses_api": False,
                    }
                },
            },
            "不再接受 use_responses_api",
        ),
        (
            {
                "config_version": 2,
                "providers": {"invalid": {"type": "openai", "api_mode": "response"}},
            },
            "api_mode 无效",
        ),
    ],
)
def test_v2_rejects_fields_moved_between_models_and_providers(config, message):
    from core.infrastructure.configs import parse_config

    with pytest.raises(ValueError, match=message):
        parse_config(config)


def test_nickname_requires_non_empty_environment_value():
    from core.infrastructure.configs import load_nicknames

    with pytest.raises(ValueError, match="至少一个非空 NICKNAME"):
        load_nicknames("")


def test_nickname_rejects_non_string_array_items():
    from core.infrastructure.configs import load_nicknames

    with pytest.raises(ValueError, match="每一项"):
        load_nicknames('["HyperBot", 1]')


def test_hosted_service_sections_name_a_credentials_profile():
    from core.infrastructure.configs import parse_config
    from test.configuration import overrides

    overrides().reload({"config_version": 2, "speech_recognition": {"credentials_profile": "deepseek_responses"}})
    assert overrides().SPEECH_RECOGNITION.credentials_profile == "deepseek_responses"
    assert overrides().SPEECH_SYNTHESIS.credentials_profile == "deepseek"
    for section in ("document_parsing", "speech_recognition", "speech_synthesis"):
        with pytest.raises(ValidationError, match="extra_forbidden"):
            parse_config({"config_version": 2, section: {"provider": "deepseek"}})
    overrides().reload({"config_version": 2})


def test_vendor_profile_fields_must_be_tables():
    from core.infrastructure.configs import parse_config
    from test.configuration import overrides

    overrides().reload({"config_version": 2})
    assert overrides().LLM_PROVIDERS["deepseek"]["safety_check"] == {"level": "high"}
    assert "safety_check" not in overrides().LLM_PROVIDERS["openai"]
    with pytest.raises((ValidationError, ValueError), match="必须是 table"):
        parse_config({"config_version": 2, "providers": {"deepseek": {"safety_check": "high"}}})



def test_harness_tool_budgets_and_private_tasks():
    from core.infrastructure.configs import LimitConfig

    assert LimitConfig().agent_tool_budgets["delegate_task"] == 4
    assert LimitConfig(agent_tool_budgets={}).agent_tool_budgets == {}
    assert LimitConfig(agent_tool_budgets={"custom": 2}).agent_tool_budgets == {"custom": 2}
    assert not LimitConfig(private_task_persistence=False).private_task_persistence
    with pytest.raises(ValidationError, match="agent_tool_budgets"):
        LimitConfig(agent_tool_budgets={"custom": 0})
