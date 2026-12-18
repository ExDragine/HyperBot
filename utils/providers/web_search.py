"""Inject provider-hosted tools at the model call boundary."""

from utils.agents.transcript import TurnMessage

WEB_SEARCH_PROMPT_HINT = (
    "\n\n本轮可用原生 `web_search` 查询公开网页和实时信息。"
)


class HostedTools:
    """A per-turn policy for adding hosted tools and handling attempt outcomes."""

    prompt_hint = ""

    def __init__(self, tools: list[dict]):
        self.tool_specs = tools

    async def additional_artifacts(self, model, messages) -> list:
        """Collect hosted outputs beyond the final message's inline media."""
        return []

    def _with_tools_and_hint(self, request, tools, hint):
        if not hint:
            return request.override(tools=tools)
        system = request.system_message or self._empty_system()
        content = [*system.content_blocks, {"type": "text", "text": hint}]
        return request.override(tools=tools, system_message=system.model_copy(update={"content": content}))

    @staticmethod
    def _empty_system():
        return TurnMessage(type="system", content="")

    def _local_tools(self, request):
        return request.tools

    def on_model_error(self, error: Exception) -> None:
        """A policy can request a same-step retry by raising RetryModelRequest."""

    def on_model_response(self, answer: TurnMessage) -> None:
        """Settle the current attempt before it becomes part of model history."""

    def prepare_request(self, request):
        tools = self._local_tools(request)
        existing = {tool.get("type") for tool in tools if isinstance(tool, dict)}
        missing = [spec for spec in self.tool_specs if spec["type"] not in existing]
        return self._with_tools_and_hint(request, [*tools, *missing], self.prompt_hint)


class WebSearch(HostedTools):
    prompt_hint = WEB_SEARCH_PROMPT_HINT

    def __init__(self, tool_types: tuple[str, ...] = ("web_search",)):
        super().__init__([{"type": name} for name in tool_types])
        self.tool_types = tool_types
