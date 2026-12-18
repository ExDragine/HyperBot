"""Optional LangChain bindings for provider policies."""

from anthropic import APIStatusError as AnthropicStatusError
from langchain.agents.middleware import AgentMiddleware
from langchain_core.exceptions import ModelAPIError, ModelInvalidRequestError
from langchain_core.messages import SystemMessage
from openai import UnprocessableEntityError

from .deepseek.agent_web import DeepSeekWebSearch, _deepseek_web_request_failed, _deepseek_web_result_unusable
from .openai.hosted_tools import OpenAIHostedTools
from .web_search import HostedTools, WebSearch

_WEB_REQUEST_ERRORS = (AnthropicStatusError, ModelAPIError, ModelInvalidRequestError, UnprocessableEntityError, ValueError)


def _legacy_web_failure(exc):
    if isinstance(exc, ModelInvalidRequestError):
        return (getattr(exc, "error_code", None) not in {"content_filter", "content_policy_violation"}
                and getattr(exc, "code", None) not in {"content_filter", "content_policy_violation"}
                and "content exists risk" not in str(exc).lower())
    return isinstance(exc, ModelAPIError) or _deepseek_web_request_failed(exc)


class HostedToolsMiddleware(HostedTools, AgentMiddleware):
    @staticmethod
    def _empty_system():
        return SystemMessage(content="")

    def wrap_model_call(self, request, handler):
        return handler(self._request_with_tools(request))

    async def awrap_model_call(self, request, handler):
        return await handler(self._request_with_tools(request))


class NativeWebSearchMiddleware(WebSearch, HostedToolsMiddleware):
    """LangChain entry point for the shared web policy."""


class DeepSeekWebSearchMiddleware(DeepSeekWebSearch, NativeWebSearchMiddleware):
    def wrap_model_call(self, request, handler):
        request = self._with_lookup_context(request)
        if self._hosted_disabled:
            return handler(self._request_without_deepseek_web(request))
        primary = self._request_with_tools(request)
        try:
            response = handler(primary)
        except _WEB_REQUEST_ERRORS as exc:
            if not _legacy_web_failure(exc):
                raise
        else:
            if not _deepseek_web_result_unusable(response):
                return response
        return handler(self._fallback_request(request))

    async def awrap_model_call(self, request, handler):
        request = self._with_lookup_context(request)
        if self._hosted_disabled:
            return await handler(self._request_without_deepseek_web(request))
        primary = self._request_with_tools(request)
        try:
            response = await handler(primary)
        except _WEB_REQUEST_ERRORS as exc:
            if not _legacy_web_failure(exc):
                raise
        else:
            if not _deepseek_web_result_unusable(response):
                return response
        return await handler(self._fallback_request(request))


class OpenAIHostedToolsMiddleware(OpenAIHostedTools, HostedToolsMiddleware):
    def wrap_model_call(self, request, handler):
        request, reservation = self._prepare_call(request)
        response = handler(request)
        self._settle(reservation, response)
        return response

    async def awrap_model_call(self, request, handler):
        request, reservation = self._prepare_call(request)
        response = await handler(request)
        self._settle(reservation, response)
        return response
