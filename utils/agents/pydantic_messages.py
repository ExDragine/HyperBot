"""Project the bounded QQ transcript into a native provider request.

Provider responses stay intact for subsequent tool rounds. The separate QQ
projection is used for delivery, quotas, citations and progress only.
"""

from dataclasses import replace
from uuid import uuid4

from langchain_core import exceptions as errors
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from pydantic_ai import exceptions as pai_errors
from pydantic_ai import messages as pai
from pydantic_ai.native_tools import (
    CodeExecutionTool,
    FileSearchTool,
    ImageGenerationTool,
    WebFetchTool,
    WebSearchTool,
)

from utils.media import inline_media_bytes, resolve_media, standard_media_block

from .pydantic_tools import LocalResult
from .usage import native_model_call


def _content(message):
    if isinstance(message.content, str):
        return message.content
    parts = []
    for block in message.content:
        if isinstance(block, str):
            parts.append(block)
        elif isinstance(block, dict) and isinstance(block.get("text"), str):
            parts.append(block["text"])
        elif data := inline_media_bytes(block):
            parts.append(pai.BinaryContent(data=data[0], media_type=data[1] or "application/octet-stream"))
    return parts or ""


def _messages(request, originals):
    result = []
    pending = []
    for msg in request.messages:
        if msg.type == "ai":
            if pending:
                result.append(pai.ModelRequest(parts=pending))
                pending = []
            result.append(originals.get(msg.id) or pai.ModelResponse(parts=[pai.TextPart(msg.text)]))
        elif msg.type == "tool":
            pending.append(pai.ToolReturnPart(
                tool_name=msg.name or "", tool_call_id=msg.tool_call_id, content=_content(msg),
                outcome="failed" if msg.status == "error" else "success",
            ))
        elif msg.type == "system":
            pending.append(pai.SystemPromptPart(msg.text))
        elif msg.type == "human":
            pending.append(pai.UserPromptPart(_content(msg)))
    result.append(pai.ModelRequest(parts=pending, instructions=request.system_message.text))
    return result


def _parameters(parameters, tools):
    functions = []
    hosted = list(parameters.native_tools)
    for spec in tools:
        if not isinstance(spec, dict):
            functions.append(spec)
            continue
        match spec["type"]:
            case "web_search" | "deepseek_web_search":
                hosted.append(WebSearchTool())
            case "deepseek_read_url":
                hosted.append(WebFetchTool())
            case "image_generation":
                hosted.append(ImageGenerationTool())
            case "code_interpreter":
                hosted.append(CodeExecutionTool())
            case "file_search":
                hosted.append(FileSearchTool(file_store_ids=spec["vector_store_ids"]))
            case _:
                raise ValueError("Unsupported hosted tool")
    return replace(parameters, function_tools=functions, native_tools=hosted)


def _prompt_message(content, source):
    blocks = []
    for item in [content] if isinstance(content, str) else content:
        if isinstance(item, pai.BinaryContent):
            kind = item.media_type.split("/")[0]
            media = resolve_media(item.data, kind if kind in {"image", "audio", "video"} else "file", declared_mime=item.media_type)
            blocks.append(standard_media_block(media))
        elif isinstance(item, (str, pai.TextContent)):
            blocks.append(item if isinstance(item, str) else item.content)
    return HumanMessage(blocks, additional_kwargs={"lc_source": source})


def _feedback(part):
    if part.outcome == "success":
        if isinstance(part.metadata, LocalResult):
            return [part.metadata.message]
        text, extra = part.model_response_str_and_user_content()
        result = [ToolMessage(text, name=part.tool_name, tool_call_id=part.tool_call_id)]
        if extra:
            result.append(_prompt_message(extra, "harness"))
        return result
    # Validation retries may enumerate hidden tools or contain raw arguments.
    return [ToolMessage("工具不可用或参数不合法，请核对本轮可用工具。", name=part.tool_name,
                        tool_call_id=part.tool_call_id, status="error")]


def _project(response, system):
    blocks = []
    calls = []
    web = {}
    for part in response.parts:
        if isinstance(part, pai.TextPart):
            details = part.provider_details or {}
            annotations = details.get("annotations") or details.get("citations") or []
            blocks.append({"type": "text", "text": part.content, "annotations": annotations})
        elif isinstance(part, pai.ToolCallPart):
            calls.append({"name": part.tool_name, "args": part.args_as_dict(), "id": part.tool_call_id})
        elif isinstance(part, pai.FilePart):
            data = part.content
            kind = data.media_type.split("/")[0]
            media = resolve_media(data.data, kind if kind in {"image", "audio", "video"} else "file",
                                  declared_mime=data.media_type)
            blocks.append(standard_media_block(media))
        elif isinstance(part, pai.NativeToolCallPart) and part.tool_name == CodeExecutionTool.kind:
            blocks.append({"type": "server_tool_call", "name": "code_interpreter", "id": part.tool_call_id,
                           "args": {}, "extras": {"container_id": part.args_as_dict().get("container_id")}})
        elif isinstance(part, pai.NativeToolCallPart) and part.tool_name in {WebSearchTool.kind, WebFetchTool.kind}:
            web[part.tool_call_id] = part
        elif isinstance(part, pai.NativeToolReturnPart) and part.tool_call_id in web and isinstance(part.content, dict):
            # Chat puts the search kind on the call, Responses on the result.
            # The news editor requires both the action and its source records.
            call = web[part.tool_call_id]
            details = {**(call.provider_details or {}), **(part.provider_details or {})}
            action = dict(call.args_as_dict())
            if "sources" in part.content:
                action["sources"] = part.content["sources"]
            blocks.append({**part.content, "type": "web_search_call", "action": action, "id": part.tool_call_id,
                           "kind": details.get("deepseek_web_tool", {}).get("kind")})
    if raw := (response.provider_details or {}).get("deepseek_content"):
        blocks = [block for block in raw if block["type"] in {
            "text", "server_tool_use", "web_search_tool_result", "web_fetch_tool_result",
        }]
    usage = response.usage
    return AIMessage(
        id=uuid4().hex, content=blocks, tool_calls=calls,
        response_metadata={"model_provider": system, "finish_reason": response.finish_reason},
        usage_metadata=usage_metadata(usage),
    )


def usage_metadata(usage):
    return {
        "input_tokens": usage.input_tokens, "output_tokens": usage.output_tokens,
        "total_tokens": usage.total_tokens, "input_token_details": {"cache_read": usage.cache_read_tokens},
        "output_token_details": {"reasoning": usage.details.get("reasoning_tokens", 0)},
    }


def _provider_error(exc):
    # Translate only at the shared retry / user-facing error boundary. Never
    # copy prompts, provider payloads or credentials into the public error.
    for source, target in (
        (pai_errors.ModelContextWindowExceededError, errors.ContextOverflowError),
        (pai_errors.ModelAuthenticationError, errors.ModelAuthenticationError),
        (pai_errors.ModelRateLimitError, errors.ModelRateLimitError),
        (pai_errors.ModelTimeoutError, errors.ModelTimeoutError),
        (pai_errors.ModelConnectionError, errors.ModelConnectionError),
        (pai_errors.ModelNotFoundError, errors.ModelNotFoundError),
    ):
        if isinstance(exc, source):
            return target(type(exc).__name__)
    if isinstance(exc, pai_errors.ModelRequestRejectedError):
        if exc.provider_error_code in {"content_filter", "content_policy_violation"} or "content exists risk" in str(exc).lower():
            return errors.ModelInvalidRequestError("Content exists risk")
        return errors.ModelInvalidRequestError("Provider rejected request")
    return errors.ModelAPIError(type(exc).__name__)


async def request_model(request, *, parameters, settings, originals, component):
    model = request.model
    history = _messages(request, originals)
    params = _parameters(parameters, request.tools)
    with native_model_call(component, model.model_name, request) as finish:
        response = await model.request(history, settings, params)
        answer = _project(response, model.system)
        finish(answer.usage_metadata)
        originals[answer.id] = response
        return answer
