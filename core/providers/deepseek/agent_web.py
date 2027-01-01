"""DeepSeek's hosted web tools and per-turn fallback."""

import logging

from pydantic_ai import exceptions as pai_errors

from core.providers.web_search import WebSearch

from .chat import DEEPSEEK_WEB_TOOLS
from .evidence import deepseek_web_calls as deepseek_web_calls
from .web import SEARCH_PROMPT_HINT, TOOL_NAMES

logger = logging.getLogger(__name__)


DEEPSEEK_WEB_SEARCH_PROMPT_HINT = (
    "\n\n本轮可用 DeepSeek 服务端联网，通过 `deepseek_web_search` 搜索，通过 `deepseek_read_url` 阅读链接。"
)

_DEEPSEEK_WEB_FALLBACK_HINT = (
    "\n\n本轮 DeepSeek 服务端搜索和网页读取暂不可用。请基于现有上下文和仍可用的工具继续原任务。"
)


def _deepseek_web_request_failed(exc: pai_errors.ModelAPIError) -> bool:
    if isinstance(exc, (pai_errors.ModelAuthenticationError, pai_errors.ModelNotFoundError,
                        pai_errors.ModelContextWindowExceededError, pai_errors.ModelRateLimitError,
                        pai_errors.ModelConnectionError, pai_errors.ModelQuotaExceededError)):
        return False
    if isinstance(exc, pai_errors.ModelRequestRejectedError):
        # DeepSeek also uses HTTP 400 for content review. Keep those refusals.
        return (
            exc.provider_error_code not in {"content_filter", "content_policy_violation"}
            and "content exists risk" not in str(exc).lower()
        )
    return True


def _deepseek_web_result_unusable(message) -> bool:
    return (
        message.finish_reason in {"stop", "end_turn"}
        and not (message.text.strip() or message.tool_calls)
        and any(
            block.get("status") == "failed"
            and isinstance(error := block.get("error"), dict) and error.get("code") == "unavailable"
            for block in deepseek_web_calls(message)
        )
    )


def _tool_name(tool):
    name = tool.get("name", "") if isinstance(tool, dict) else getattr(tool, "name", "")
    return str(name).casefold()


class DeepSeekWebSearch(WebSearch):
    prompt_hint = DEEPSEEK_WEB_SEARCH_PROMPT_HINT

    def __init__(self):
        super().__init__(DEEPSEEK_WEB_TOOLS)
        self._hosted_disabled = False

    def _local_tools(self, request):
        # The standalone tools stay registered with the agent, but the hosted search
        # and its standalone equivalent have the same name.
        return [tool for tool in request.tools if _tool_name(tool) not in TOOL_NAMES]

    def _request_without_deepseek_web(self, request):
        tools = [
            tool for tool in request.tools
            if not isinstance(tool, dict) or tool.get("type") not in DEEPSEEK_WEB_TOOLS
        ]
        hint = _DEEPSEEK_WEB_FALLBACK_HINT
        if TOOL_NAMES.issubset(_tool_name(tool) for tool in tools):
            hint += SEARCH_PROMPT_HINT
        return self._with_tools_and_hint(request, tools, hint)

    def prepare_request(self, request):
        if self._hosted_disabled:
            return self._request_without_deepseek_web(request)
        return super().prepare_request(request)

    def _retry_without_hosted_tools(self):
        logger.warning("DeepSeek web tools failed. Continuing the current Agent turn without them.")
        self._hosted_disabled = True
        raise pai_errors.RetryModelRequest() from None

    def on_model_error(self, error: Exception) -> None:
        if not self._hosted_disabled and isinstance(error, pai_errors.ModelAPIError) and _deepseek_web_request_failed(error):
            self._retry_without_hosted_tools()

    def on_model_response(self, answer) -> None:
        if not self._hosted_disabled and _deepseek_web_result_unusable(answer):
            self._retry_without_hosted_tools()
