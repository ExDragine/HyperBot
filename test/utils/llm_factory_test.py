# ruff: noqa: S101


import pytest

import utils.llm_factory as factory
from utils.providers import vendor_for


def _first_party(model, provider):
    """Name of the vendor whose official endpoint the route reaches, if any."""
    vendor = vendor_for(factory._route(model, provider))
    return vendor.name if vendor else None


def _deepseek_mode(model, provider):
    route = factory._route(model, provider)
    return route.api_mode if _first_party(model, provider) == "deepseek" else None


def test_catalog_profile_for_model_and_prefixed_id():
    assert factory.catalog_model_profile("vendor-private-model", "openai") is None
    for name in ["gemini-2.5-flash", "openrouter/google/gemini-2.5-flash"]:
        profile = factory.catalog_model_profile(name, "google")
        assert profile["max_input_tokens"] == 1_048_576
        assert profile["image_inputs"] and profile["tool_calling"]



@pytest.mark.parametrize(
    ("model_id", "max_input", "output", "audio", "video", "status"),
    [
        ("gpt-6.1-sol", 1_050_000, 128_000, False, False, "active"),
        ("mimo-v2.6-pro", 1_048_576, 131_072, True, True, "active"),
        ("qwen3.8-omni-flash", 1_000_000, 131_072, True, True, "active"),
        ("step-5-preview", 1_000_000, 64_000, False, True, "preview"),
        ("mistral-large-4", 1_000_000, None, False, False, "preview"),
        ("gpt-6.2-astra", 922_000, 128_000, False, False, "active"),
        ("gpt-6.1-terra", 1_050_000, 128_000, False, False, "active"),
    ],
)
def test_new_model_profiles_preserve_modalities_limits_and_status(model_id, max_input, output, audio, video, status):
    profile = factory.catalog_model_profile(f"gateway/{model_id}", "openai")

    assert profile is not None
    assert profile["max_input_tokens"] == max_input
    assert profile.get("max_output_tokens") == output
    assert profile["image_inputs"] is True
    assert profile["audio_inputs"] is audio
    assert profile["video_inputs"] is video
    assert profile["tool_calling"] is True
    assert profile["status"] == status


@pytest.mark.parametrize(("name", "provider", "model_type"), [
    ("gpt-4o", "openai", "OpenAIChatModel"),
    ("o3", None, "OpenAIChatModel"),
    ("o1-mini", None, "OpenAIChatModel"),
    ("o4-mini", None, "OpenAIChatModel"),
    ("mistral-7b-instruct", None, "OpenAIChatModel"),
    ("claude-3-5-sonnet-20241022", None, "AnthropicModel"),
    ("deepseek-v4-flash", None, "DeepSeekChatModel"),
    ("gemini-2.5-flash", None, "GoogleModel"),
    ("custom-sonnet", "anthropic", "AnthropicModel"),
    ("openai/gpt-5.4-nano", None, "OpenAIChatModel"),
    ("google/gemini-2.5-flash", None, "GoogleModel"),
    ("anthropic/claude-3-5-sonnet-20241022", None, "AnthropicModel"),
    ("deepseek/deepseek-v4-flash", None, "DeepSeekChatModel"),
])
def test_routes_use_native_models_without_rewriting_id(monkeypatch, name, provider, model_type):
    monkeypatch.setitem(factory.EnvConfig.LLM_PROVIDERS, "openai", {"type":"openai", "api_mode":"chat_completions"})
    model = factory.create_agent_model(name, provider, timeout=30, max_retries=2)
    assert type(model).__name__ == model_type
    assert model.model_name == name
    assert model.settings["timeout"] == 30 and model.settings["max_retries"] == 2


def test_deepseek_responses_routes_through_its_native_provider():
    model = factory.create_agent_model("deepseek-v4-pro", "deepseek_responses", verbosity="low")
    assert type(model).__name__ == "DeepSeekResponsesModel"
    assert model.settings["openai_text_verbosity"] == "low"
    assert factory.provider_uses_responses_api("deepseek-v4-pro", "deepseek_responses") is True
    assert factory.model_supports_native_web_search("deepseek-v4-pro", "deepseek_responses") is False
    assert _first_party("deepseek-v4-pro", "deepseek_responses") != "openai"
    assert (
        _deepseek_mode("deepseek-v4-pro", "deepseek_responses")
        == "responses"
    )


def test_deepseek_reasoning_effort_uses_v4_values(monkeypatch):
    monkeypatch.setattr(
        factory.EnvConfig,
        "LLM_PROVIDERS",
        {
            "deepseek_responses": {
                "type": "openai",
                "api_mode": "responses",
                "base_url": "https://api.deepseek.com",
            }
        },
    )

    assert factory.normalize_reasoning_effort(
        "deepseek-v4-pro", "deepseek_responses", "medium"
    ) == "high"
    assert factory.normalize_reasoning_effort(
        "deepseek-v4-pro", "deepseek_responses", "xhigh"
    ) == "max"


@pytest.mark.parametrize(
    "base_url",
    ["", "https://api.openai.com", "https://api.openai.com/v1/", "https://API.OPENAI.COM:443/v1"],
)
def test_official_openai_route_detection_accepts_only_first_party_endpoints(monkeypatch, base_url):
    monkeypatch.setattr(
        factory.EnvConfig,
        "LLM_PROVIDERS",
        {
            "first_party": {
                "type": "openai",
                "api_mode": "responses",
                "base_url": base_url,
                "api_key": "sk-test",
            }
        },
    )

    assert _first_party("gpt-5.4", "first_party") == "openai"
    assert factory.model_supports_native_web_search("gpt-5.4", "first_party") is True


def test_openai_native_web_search_requires_responses_api(monkeypatch):
    monkeypatch.setattr(
        factory.EnvConfig,
        "LLM_PROVIDERS",
        {
            "openai_chat_completions": {
                "type": "openai",
                "api_mode": "chat_completions",
                "native_web_search": True,
                "base_url": "https://api.openai.com/v1",
                "api_key": "sk-test",
            }
        },
    )

    assert _first_party("gpt-5.4", "openai_chat_completions") == "openai"
    assert factory.model_supports_native_web_search("gpt-5.4", "openai_chat_completions") is False


def test_openai_web_search_respects_switch_and_model_capabilities(monkeypatch):
    profile = {"type": "openai", "api_mode": "responses", "base_url": "https://api.openai.com", "native_web_search": False}
    monkeypatch.setattr(factory.EnvConfig, "LLM_PROVIDERS", {"openai": profile})
    assert factory.model_supports_native_web_search("gpt-5.4", "openai") is False
    profile["native_web_search"] = True
    assert factory.model_supports_native_web_search("gpt-image-2", "openai") is False
    assert factory.model_supports_native_web_search("gpt-5.4", "openai") is True


@pytest.mark.parametrize(
    "model,mode,base_url,setting,expected",
    [
        ("gpt-5.4", "responses", "https://api.openai.com", None, True),
        ("gpt-6-luna", "responses", "https://api.openai.com", None, True),
        ("gpt-6.2-sol", "responses", "https://api.openai.com", None, True),
        ("gpt-5.4-nano", "responses", "https://api.openai.com", True, False),
        ("gpt-5.5-pro", "responses", "https://api.openai.com", True, False),
        ("gpt-5.4", "responses", "https://api.openai.com", False, False),
        ("gpt-5-mini", "responses", "https://api.openai.com", True, False),
        ("gpt-5.4", "chat_completions", "https://api.openai.com", True, False),
        ("gpt-5.4", "responses", "https://gateway.example.com/v1", None, False),
        ("gateway-model", "responses", "https://gateway.example.com/v1", True, True),
    ],
)
def test_tool_search_uses_effective_provider_route(monkeypatch, model, mode, base_url, setting, expected):
    monkeypatch.setattr(factory.EnvConfig, "LLM_PROVIDERS", {"openai": {
        "type": "openai", "api_mode": mode, "base_url": base_url, "native_tool_search": setting,
    }})
    assert factory.provider_supports_tool_search(model, "openai") is expected


@pytest.mark.parametrize(("model", "mode", "base", "expected"), [
    ("gpt-6.2-sol", "responses", "https://api.openai.com/v1", {"file_search", "code_interpreter", "image_generation"}),
    ("gpt-5.4-pro", "responses", "https://api.openai.com", {"file_search", "image_generation"}),
    ("gpt-6.2-sol", "chat_completions", "https://api.openai.com/v1", set()),
    ("gpt-6.2-sol", "responses", "https://proxy.example/v1", set()),
    ("gpt-6.2-sol", "responses", "https://api.openai.com.example/v1", set()),
    ("gpt-unknown", "responses", "https://api.openai.com", set()),
    ("gpt-image-2", "responses", "https://api.openai.com", set()),
    ("other-model", "responses", "https://api.openai.com", set()),
])
def test_hosted_tools_follow_official_model_and_workspace(monkeypatch, model, mode, base, expected):
    profile = {"type": "openai", "api_mode": mode, "file_search_vector_stores": {"group-1": ["vs_group"]}}
    monkeypatch.setenv("OPENAI_API_BASE", base)
    monkeypatch.setattr(factory.EnvConfig, "LLM_PROVIDERS", {"custom": profile})
    monkeypatch.setattr(factory.EnvConfig, "PAINT_MODULE_ENABLED", True)

    def specs(workspace):
        middleware = factory.provider_hosted_tools_middleware(model, "custom", workspace_key=workspace)
        return {tool["type"]: tool for tool in middleware.tool_specs} if middleware else {}

    actual = specs("group-1")
    assert actual.keys() == expected
    if "file_search" in expected:
        assert actual["file_search"]["vector_store_ids"] == ["vs_group"]
    assert specs("dm-1").keys() == expected - {"file_search"}
    profile["native_code_interpreter"] = False
    monkeypatch.setattr(factory.EnvConfig, "PAINT_MODULE_ENABLED", False)
    assert specs("group-1").keys() == expected & {"file_search"}


def test_openai_environment_endpoint_and_retention_are_used_by_the_same_route(monkeypatch):
    profile = {"type": "openai", "api_mode": "responses", "api_key": "fixture-key"}
    monkeypatch.setattr(factory.EnvConfig, "LLM_PROVIDERS", {"openai": profile})
    monkeypatch.setenv("OPENAI_API_BASE", "https://gateway.example.com/v1")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://other.example.com/v1")
    client = factory.create_agent_model("gpt-5.4", "openai")
    assert _first_party("gpt-5.4", "openai") != "openai"
    assert not factory.model_supports_native_web_search("gpt-5.4", "openai")
    assert str(client.base_url).rstrip("/") == "https://gateway.example.com/v1"
    assert client.settings["openai_store"] is False

    profile["base_url"] = "https://api.openai.com"
    client = factory.create_agent_model("gpt-5.4", "openai")
    assert _first_party("gpt-5.4", "openai") == "openai"
    assert str(client.base_url).rstrip("/") == "https://api.openai.com/v1"
    assert client.settings["openai_store"] is False

    profile["responses_store"] = True
    client = factory.create_agent_model("gpt-5.4", "openai")
    assert client.settings["openai_store"] is True


def test_responses_proxy_can_explicitly_enable_native_web_search(monkeypatch):
    monkeypatch.setattr(
        factory.EnvConfig,
        "LLM_PROVIDERS",
        {
            "responses_proxy": {
                "type": "openai",
                "api_mode": "responses",
                "native_web_search": True,
                "base_url": "https://gateway.example.com/v1",
                "api_key": "sk-test",
            }
        },
    )

    assert _first_party("gpt-5.4", "responses_proxy") != "openai"
    assert factory.model_supports_native_web_search("gpt-5.4", "responses_proxy") is True


@pytest.mark.parametrize(
    ("provider_type", "api_mode", "base_url"),
    [
        ("openai", "responses", "https://api.deepseek.com"),
        ("openai", "responses", "https://openrouter.ai/api/v1"),
        ("openai", "responses", "https://api.openai.com.example.com/v1"),
        ("openai", "responses", "http://api.openai.com/v1"),
        ("openai", "responses", "https://api.openai.com/v2"),
        ("openai", "responses", "https://api.openai.com/v1?proxy=1"),
        ("deepseek", "chat_completions", ""),
        ("anthropic", "messages", "https://api.deepseek.com/anthropic"),
    ],
)
def test_official_openai_route_detection_rejects_compatible_and_non_openai_routes(
    monkeypatch,
    provider_type,
    api_mode,
    base_url,
):
    monkeypatch.setattr(
        factory.EnvConfig,
        "LLM_PROVIDERS",
        {
            "candidate": {
                "type": provider_type,
                "api_mode": api_mode,
                "base_url": base_url,
                "api_key": "sk-test",
            }
        },
    )

    assert _first_party("model", "candidate") != "openai"


@pytest.mark.parametrize(
    ("provider_type", "api_mode", "base_url", "model"),
    [
        ("deepseek", "chat_completions", "https://deepseek.example.com/v1", "deepseek-chat"),
        ("openai", "responses", "https://openrouter.ai/api/v1", "deepseek-v4-pro"),
        ("openai", "responses", "", "deepseek-v4-pro"),
        ("anthropic", "messages", "https://anthropic.example.com", "deepseek-v4-pro"),
        ("anthropic", "messages", "", "deepseek-v4-pro"),
        ("anthropic", "messages", "https://api.deepseek.com/anthropic", "claude-sonnet-4"),
        ("openai", "responses", "https://user@api.deepseek.com/v1", "deepseek-v4-pro"),
    ],
)
def test_official_deepseek_route_detection_rejects_proxies_and_wrong_models(
    monkeypatch,
    provider_type,
    api_mode,
    base_url,
    model,
):
    monkeypatch.setattr(
        factory.EnvConfig,
        "LLM_PROVIDERS",
        {
            "candidate": {
                "type": provider_type,
                "api_mode": api_mode,
                "base_url": base_url,
                "api_key": "sk-test",
            }
        },
    )

    assert _deepseek_mode(model, "candidate") is None


def test_deepseek_responses_does_not_advertise_native_web_search(monkeypatch):
    monkeypatch.setattr(
        factory.EnvConfig,
        "LLM_PROVIDERS",
        {
            "official_deepseek": {
                "type": "openai",
                "api_mode": "responses",
                "base_url": "https://api.deepseek.com/v1/",
                "api_key": "sk-deepseek-responses",
            }
        },
    )

    supported, reason = factory.native_web_search_support(
        "deepseek-future-model",
        "official_deepseek",
    )

    assert supported is False
    assert "official Flash" in reason
    assert factory.model_supports_native_web_search(
        "deepseek-future-model",
        "official_deepseek",
    ) is False


def test_responses_proxy_can_explicitly_opt_in_to_native_web_search(monkeypatch):
    monkeypatch.setattr(
        factory.EnvConfig,
        "LLM_PROVIDERS",
        {
            "responses_proxy": {
                "type": "openai",
                "api_mode": "responses",
                "base_url": "https://proxy.example.com/v1",
                "api_key": "sk-test",
                "native_web_search": True,
            }
        },
    )

    supported, reason = factory.native_web_search_support("model", "responses_proxy")

    assert supported is True
    assert "explicitly opted in" in reason


@pytest.mark.parametrize(("adapter", "mode", "protocol"), [
    ("openai", "responses", "Responses"),
    ("deepseek", "chat_completions", "Chat Completions"),
    ("anthropic", "messages", "Messages"),
])
def test_deepseek_hosted_search_is_enabled_for_official_flash(monkeypatch, adapter, mode, protocol):
    endpoint = "https://api.deepseek.com/anthropic" if mode == "messages" else "https://api.deepseek.com"
    monkeypatch.setattr(factory.EnvConfig, "LLM_PROVIDERS", {"deepseek_route": {
        "type": adapter, "api_mode": mode, "base_url": endpoint,
    }})
    supported, reason = factory.native_web_search_support("deepseek-flash", "deepseek_route")
    assert supported and f"Flash {protocol}" in reason
    assert factory.native_web_search_tools("deepseek-flash", "deepseek_route") == (
        "deepseek_web_search", "deepseek_read_url",
    )


def test_deepseek_hosted_web_rejects_compatible_messages_gateways(monkeypatch):
    monkeypatch.setattr(
        factory.EnvConfig,
        "LLM_PROVIDERS",
        {
            "deepseek_route": {
                "type": "anthropic",
                "api_mode": "messages",
                "base_url": "https://proxy.example.com/anthropic",
                "native_web_search": True,
            }
        },
    )

    supported, reason = factory.native_web_search_support("deepseek-flash", "deepseek_route")

    assert not supported
    assert "Responses" in reason


def test_deepseek_hosted_web_respects_endpoint_from_sdk_environment(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_BASE", "https://proxy.example.com/v1")

    assert not factory.model_supports_native_web_search("deepseek-flash", "deepseek")


@pytest.mark.parametrize(
    ("model", "base_url"),
    [
        ("deepseek-v4-pro", "https://openrouter.ai/api/v1"),
        ("gpt-5.4", "https://openrouter.ai/api/v1"),
        ("deepseek-v4-pro", "https://api.deepseek.com.example.com"),
        ("deepseek-v4-pro", "https://api.deepseek.com/anthropic"),
        ("gpt-5.4", "https://api.deepseek.com"),
    ],
)
def test_native_web_search_rejects_non_official_deepseek_routes(monkeypatch, model, base_url):
    monkeypatch.setattr(
        factory.EnvConfig,
        "LLM_PROVIDERS",
        {
            "responses_proxy": {
                "type": "openai",
                "api_mode": "responses",
                "base_url": base_url,
                "api_key": "sk-test",
            }
        },
    )

    assert factory.model_supports_native_web_search(model, "responses_proxy") is False


def test_deepseek_anthropic_routes_through_chat_anthropic(monkeypatch):
    monkeypatch.setattr(
        factory.EnvConfig,
        "LLM_PROVIDERS",
        {
            "deepseek_anthropic": {
                "type": "anthropic",
                "api_mode": "messages",
                "base_url": "https://api.deepseek.com/anthropic",
                "api_key": "sk-deepseek-anthropic",
            }
        },
    )

    model = factory.create_agent_model("deepseek-v4-pro", "deepseek_anthropic")
    assert type(model).__name__ == "AnthropicModel"
    assert factory.provider_uses_responses_api("deepseek-v4-pro", "deepseek_anthropic") is False
    assert factory.model_supports_native_web_search("deepseek-v4-pro", "deepseek_anthropic") is False
    assert _first_party("deepseek-v4-pro", "deepseek_anthropic") != "openai"
    assert (
        _deepseek_mode("deepseek-v4-pro", "deepseek_anthropic")
        == "messages"
    )


@pytest.mark.parametrize(
    "base_url",
    ["", "https://api.anthropic.com", "https://api.anthropic.com/v1/"],
)
def test_official_anthropic_route_detection_accepts_first_party_endpoints(monkeypatch, base_url):
    monkeypatch.setattr(
        factory.EnvConfig,
        "LLM_PROVIDERS",
        {
            "first_party": {
                "type": "anthropic",
                "api_mode": "messages",
                "base_url": base_url,
                "api_key": "sk-test",
            }
        },
    )

    assert _first_party("claude-sonnet-4", "first_party") == "anthropic"


@pytest.mark.parametrize(
    "base_url",
    [
        "https://api.deepseek.com/anthropic",
        "https://anthropic.example.com",
        "http://api.anthropic.com/v1",
        "https://api.anthropic.com.example.com/v1",
    ],
)
def test_official_anthropic_route_detection_rejects_other_endpoints(monkeypatch, base_url):
    monkeypatch.setattr(
        factory.EnvConfig,
        "LLM_PROVIDERS",
        {
            "candidate": {
                "type": "anthropic",
                "api_mode": "messages",
                "base_url": base_url,
                "api_key": "sk-test",
            }
        },
    )

    assert _first_party("claude-sonnet-4", "candidate") != "anthropic"


@pytest.mark.parametrize(("adapter", "mode", "expected"), [
    ("openai", "chat_completions", "OpenAIChatModel"),
    ("openai", "responses", "OpenAIResponsesModel"),
    ("anthropic", "messages", "AnthropicModel"),
    ("deepseek", "chat_completions", "DeepSeekChatModel"),
    ("google", "generate_content", "GoogleModel"),
])
def test_configured_provider_filters_protocol_specific_options(monkeypatch, adapter, mode, expected):
    url = "https://proxy.example/v1"
    monkeypatch.setitem(factory.EnvConfig.LLM_PROVIDERS, "custom", {
        "type": adapter, "api_mode": mode, "base_url": url, "api_key": "fixture",
        "signal_extra_body": {"private_decision_setting": True},
    })
    model = factory.create_agent_model(
        "custom-model", "custom", timeout=45, extra_body={"top_k": 3}, reasoning_effort="medium",
        verbosity="low", tags=["t"], streaming=False,
    )
    assert type(model).__name__ == expected
    if adapter != "google":
        assert str(model.base_url).rstrip("/") == url
    settings = model.settings
    assert settings["timeout"] == 45
    assert "tags" not in settings and "streaming" not in settings
    if adapter in ("openai", "deepseek"):
        assert settings["extra_body"] == {"top_k": 3}
        assert settings["openai_reasoning_effort"] == "medium"
    else:
        assert "extra_body" not in settings and not any(k.startswith("openai_") for k in settings)
    assert ("openai_text_verbosity" in settings) == (mode == "responses")


def test_unknown_provider_profile_raises():
    with pytest.raises(ValueError, match="未知 LLM provider profile"):
        factory.create_agent_model(model="gpt-4o", provider="missing")


@pytest.mark.parametrize("removed_kwarg", ["endpoint", "use_responses_api"])
def test_removed_model_routing_kwargs_raise(removed_kwarg):
    with pytest.raises(TypeError, match=removed_kwarg):
        factory.create_agent_model(model="gpt-4o", **{removed_kwarg: "value"})


def test_model_capabilities_default_to_text(monkeypatch):
    assert factory.get_model_capabilities("unknown-model") == {"text"}
    assert factory.model_supports("unknown-model", "text") is True
    assert factory.model_supports("unknown-model", "vision") is False


def test_model_capabilities_use_model_specific_config(monkeypatch):
    monkeypatch.setattr(factory.EnvConfig, "BASIC_MODEL", "basic-model")
    monkeypatch.setattr(factory.EnvConfig, "BASIC_MODEL_CAPABILITIES", ["text", "vision"])

    assert factory.get_model_capabilities("basic-model") == {"text", "vision"}
    assert factory.model_supports("basic-model", "vision") is True


def test_model_capabilities_treat_image_as_vision(monkeypatch):
    monkeypatch.setattr(factory.EnvConfig, "BASIC_MODEL", "basic-model")
    monkeypatch.setattr(factory.EnvConfig, "BASIC_MODEL_CAPABILITIES", ["text", "image"])

    assert factory.get_model_capabilities("basic-model", role="basic") == {"text", "vision"}
    assert factory.model_supports("basic-model", "vision", role="basic") is True
    assert factory.model_supports("basic-model", "image", role="basic") is True


def test_model_capabilities_fall_back_to_catalog_for_unconfigured_role(monkeypatch):
    monkeypatch.setattr(factory.EnvConfig, "ADVAN_MODEL", "catalog-model")
    monkeypatch.setattr(factory.EnvConfig, "ADVAN_MODEL_CAPABILITIES", [])
    monkeypatch.setattr(
        factory,
        "catalog_model_profile",
        lambda *_args: {
            "text_inputs": True,
            "image_inputs": True,
            "audio_inputs": True,
            "video_inputs": True,
            "pdf_inputs": True,
        },
    )

    assert factory.get_model_capabilities("catalog-model", role="advanced") == {
        "text",
        "vision",
        "audio",
        "video",
        "file",
    }


def test_model_capabilities_are_resolved_by_role_for_shared_model(monkeypatch):
    monkeypatch.setattr(factory.EnvConfig, "BASIC_MODEL", "shared-model")
    monkeypatch.setattr(factory.EnvConfig, "ADVAN_MODEL", "shared-model")
    monkeypatch.setattr(factory.EnvConfig, "BASIC_MODEL_CAPABILITIES", ["text"])
    monkeypatch.setattr(factory.EnvConfig, "ADVAN_MODEL_CAPABILITIES", ["text", "vision"])

    assert factory.model_supports("shared-model", "vision", role="basic") is False
    assert factory.model_supports("shared-model", "vision", role="advanced") is True
    assert factory.model_supports("shared-model", "vision") is True


def test_model_capabilities_use_signal_model_config(monkeypatch):
    monkeypatch.setattr(factory.EnvConfig, "SIGNAL_MODEL", "signal-model")
    monkeypatch.setattr(factory.EnvConfig, "SIGNAL_MODEL_CAPABILITIES", ["text"])

    assert factory.get_model_capabilities("signal-model") == {"text"}
    assert factory.model_supports("signal-model", "text") is True
    assert factory.model_supports("signal-model", "vision") is False


def test_provider_capabilities_do_not_override_model_capabilities(monkeypatch):
    monkeypatch.setattr(factory.EnvConfig, "BASIC_MODEL", "basic-model")
    monkeypatch.setattr(factory.EnvConfig, "BASIC_MODEL_CAPABILITIES", [])
    monkeypatch.setattr(
        factory.EnvConfig,
        "LLM_PROVIDERS",
        {
            "text_gateway": {
                "type": "openai",
                "api_mode": "responses",
                "capabilities": ["text", "vision"],
            }
        },
    )

    assert factory.get_model_capabilities("basic-model") == {"text"}
    assert factory.model_supports("basic-model", "vision") is False


def test_openai_62_omits_temperature_and_maps_unsupported_effort(monkeypatch):
    profile = {"type": "openai", "api_mode": "responses", "base_url": "https://api.openai.com"}
    monkeypatch.setattr(factory.EnvConfig, "LLM_PROVIDERS", {"openai": profile})
    client = factory.create_agent_model("gpt-6.2-sol", "openai", temperature=0, reasoning_effort="none")
    assert "temperature" not in client.settings
    assert client.settings["openai_reasoning_effort"] == "low"
    assert "vision" in factory.get_model_capabilities("gpt-6.2-sol")
    assert factory.model_supports_native_web_search("gpt-6.2-sol", "openai")

    profile["base_url"] = "https://gateway.example.com/v1"
    client = factory.create_agent_model("gpt-6.2-sol", "openai", temperature=0, reasoning_effort="none")
    assert client.settings["temperature"] == 0
    assert client.settings["openai_reasoning_effort"] == "none"
