"""Support explicitly injected LangChain models without importing them in the native runtime."""

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from pydantic_ai import Tool
from pydantic_ai import messages as pai
from pydantic_ai.models import Model, check_allow_model_requests
from pydantic_ai.usage import RequestUsage

from utils.tool_registry import ToolSpec

from .legacy_usage import ModelCallbacks
from .transcript import TurnMessage
from .usage import _current_usage


def _legacy_message(message):
    if not isinstance(message, TurnMessage):
        return message
    common = {"content": message.content, "id": message.id, "additional_kwargs": message.additional_kwargs}
    if message.type == "tool":
        return ToolMessage(**common, tool_call_id=message.tool_call_id, name=message.name,
                           artifact=message.artifact, status=message.status)
    if message.type == "ai":
        return AIMessage(**common, tool_calls=message.tool_calls)
    return (SystemMessage if message.type == "system" else HumanMessage)(**common)


class InjectedGraphModel(Model):
    """Compatibility for explicitly supplied non-Pydantic test or plugin models."""

    def __init__(self, turn):
        super().__init__()
        self.turn = turn
        if collector := _current_usage.get():
            turn.config = {**turn.config, "callbacks": [ModelCallbacks(collector)]}

    @property
    def model_name(self):
        return getattr(self.turn.model, "model_name", None) or "hyperbot"

    @property
    def system(self):
        return "hyperbot"

    async def request(self, messages, model_settings, model_request_parameters):
        check_allow_model_requests()
        request = self.turn.prepare_attempt(messages, model_request_parameters.function_tools)
        tools = []
        for item in request.tools:
            if isinstance(item, dict):
                tools.append(item)
                continue
            original = self.turn.registry.get(item.name)
            if original is not None and not isinstance(original, (Tool, ToolSpec)):
                tools.append(original)
            else:
                tools.append({"type": "function", "function": {
                    "name": item.name, "description": item.description or "", "parameters": item.parameters_json_schema,
                }})
        model = request.model.bind_tools(tools) if tools else request.model
        transcript = [_legacy_message(message) for message in [request.system_message, *request.messages]]
        answer = await model.ainvoke(transcript, config=self.turn.config)
        self.turn.answer = answer
        parts: list[pai.ModelResponsePart] = [pai.ToolCallPart(c["name"], c["args"], c["id"]) for c in answer.tool_calls]
        if answer.text:
            parts.insert(0, pai.TextPart(answer.text))
        usage = answer.usage_metadata or {}
        return pai.ModelResponse(
            parts=parts, model_name=self.model_name,
            usage=RequestUsage(input_tokens=usage.get("input_tokens", 0), output_tokens=usage.get("output_tokens", 0)),
        )
