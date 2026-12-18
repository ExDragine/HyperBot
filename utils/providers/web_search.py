"""Inject provider-hosted tools at the model call boundary."""

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import SystemMessage

WEB_SEARCH_PROMPT_HINT = (
    "\n\n本轮可用原生 `web_search` 查询公开网页和实时信息。"
)


class HostedTools:
    """Inject tool dictionaries after middleware that expects local tool objects."""

    prompt_hint = ""

    def __init__(self, tools: list[dict]):
        self.tool_specs = tools

    async def additional_artifacts(self, model, messages) -> list:
        """Collect hosted outputs beyond the final message's inline media."""
        return []

    @staticmethod
    def _with_tools_and_hint(request, tools, hint):
        if not hint:
            return request.override(tools=tools)
        system = request.system_message or SystemMessage(content="")
        content = [*system.content_blocks, {"type": "text", "text": hint}]
        return request.override(tools=tools, system_message=system.model_copy(update={"content": content}))

    def _local_tools(self, request):
        return request.tools

    def _request_with_tools(self, request):
        tools = self._local_tools(request)
        existing = {tool.get("type") for tool in tools if isinstance(tool, dict)}
        missing = [spec for spec in self.tool_specs if spec["type"] not in existing]
        return self._with_tools_and_hint(request, [*tools, *missing], self.prompt_hint)


class HostedToolsMiddleware(HostedTools, AgentMiddleware):
    def wrap_model_call(self, request, handler):
        return handler(self._request_with_tools(request))

    async def awrap_model_call(self, request, handler):
        return await handler(self._request_with_tools(request))


class WebSearch(HostedTools):
    prompt_hint = WEB_SEARCH_PROMPT_HINT

    def __init__(self, tool_types: tuple[str, ...] = ("web_search",)):
        super().__init__([{"type": name} for name in tool_types])
        self.tool_types = tool_types


class NativeWebSearchMiddleware(WebSearch, HostedToolsMiddleware):
    """LangChain entry point for the shared web policy."""
