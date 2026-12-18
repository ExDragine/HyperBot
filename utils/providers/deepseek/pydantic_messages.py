"""DeepSeek's signed web extensions on the native Anthropic Messages transport."""

from dataclasses import replace
from typing import Any, cast

from pydantic_ai import exceptions as pai_errors
from pydantic_ai.messages import ModelResponse
from pydantic_ai.models.anthropic import AnthropicModel
from pydantic_ai.native_tools import WebFetchTool, WebSearchTool

from .chat import DEEPSEEK_WEB_TOOLS

_NAMES = {WebSearchTool: "deepseek_web_search", WebFetchTool: "deepseek_read_url"}


class DeepSeekMessagesModel(AnthropicModel):
    """Keep SDK auth, error mapping, regular tools and multimodal inputs intact.

    The two codec hooks below are specific to the locked AnthropicModel. Web
    blocks are opaque to Anthropic and must be replayed in their original order.
    Store them on the response, never on the shared model or in the QQ database.
    """

    async def _prepare_messages_create(self, messages, model_settings, model_request_parameters, **kwargs):
        native = model_request_parameters.native_tools
        local = replace(model_request_parameters, native_tools=[t for t in native if type(t) not in _NAMES])
        prepared = await super()._prepare_messages_create(messages, model_settings, local, **kwargs)
        for tool in native:
            if name := _NAMES.get(type(tool)):
                prepared.tools.append(cast(Any, {"type": name, "name": name}))

        # Match by actual function-call id, not by message position. The SDK
        # can merge adjacent messages, and the history budget can remove turns.
        originals = {
            part.tool_call_id: raw
            for message in messages if isinstance(message, ModelResponse)
            if (raw := (message.provider_details or {}).get("deepseek_content"))
            for part in message.tool_calls
        }
        for message in prepared.anthropic_messages:
            if message["role"] == "assistant":
                for block in message["content"]:
                    if isinstance(block, dict) and block["type"] == "tool_use" and block["id"] in originals:
                        message["content"] = originals[block["id"]]
                        break
        return prepared

    def _process_response(self, response: Any, *args, **kwargs) -> ModelResponse:
        # A protocol error may arrive inside a successful HTTP response.
        if getattr(response, "type", None) == "error":
            error = getattr(response, "error", None)
            fields = error if isinstance(error, dict) else {}
            kind = fields.get("type")
            category = {
                "api_error": pai_errors.ModelServerError,
                "overloaded_error": pai_errors.ModelOverloadedError,
                "rate_limit_error": pai_errors.ModelRateLimitError,
                "authentication_error": pai_errors.ModelAuthenticationError,
                "permission_error": pai_errors.ModelAuthenticationError,
                "not_found_error": pai_errors.ModelNotFoundError,
            }.get(kind, pai_errors.ModelRequestRejectedError)
            code = fields.get("code") or kind
            if "content exists risk" in str(fields.get("message", "")).lower():
                code = "content_policy_violation"
            raise category(self.model_name, "DeepSeek Messages failed", provider_error_code=code)
        raw = [
            item if isinstance(item, dict) else item.model_dump(mode="json", exclude_none=True)
            for item in response.content
        ]
        if not any(item.get("name") in DEEPSEEK_WEB_TOOLS and item["type"] == "server_tool_use" for item in raw):
            return super()._process_response(response, *args, **kwargs)
        # Preserve the extension fields even when the outer SDK union does
        # not recognize DeepSeek's tool name or signature.
        regular = [
            block for block, item in zip(response.content, raw, strict=True)
            if item["type"] not in {"server_tool_use", "web_search_tool_result", "web_fetch_tool_result"}
        ]
        result = super()._process_response(response.model_copy(update={"content": regular}), *args, **kwargs)
        result.provider_details = {**(result.provider_details or {}), "deepseek_content": raw}
        return result
