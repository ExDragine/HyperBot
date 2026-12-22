"""Project the bounded QQ transcript into a native provider request.

Provider responses stay intact for subsequent tool rounds. The separate QQ
projection is used for delivery, quotas, citations and progress only.
"""

from dataclasses import replace
from uuid import uuid4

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
from .transcript import TurnMessage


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


def _live_parts(messages):
    for item in messages:
        if isinstance(item, pai.ModelResponse):
            yield item
        else:
            yield from (part for part in item.parts if isinstance(part, pai.ToolReturnPart))


def _retained_response(native):
    response = next(native, None)
    if not isinstance(response, pai.ModelResponse):
        raise ValueError("Missing native response in retained history")
    return response


def _bounded_receipt(part, msg):
    if not isinstance(part, pai.ToolReturnPart) or (part.tool_name, part.tool_call_id) != (msg.name, msg.tool_call_id):
        raise ValueError("Tool receipt does not match the retained SDK history")
    # Keep typed tool kind, call identity, retry and deferred approval
    # provenance. Only the sanitized, media-budgeted content may be sent.
    outcome = "failed" if msg.status == "error" and part.outcome == "success" else part.outcome
    return replace(part, content=_content(msg), outcome=outcome, metadata=None)


def _messages(request, live=()):
    """Preserve the SDK's native response and tool sequence, including repeated IDs.

    Approved QQ history is prepended by the host. Only the trailing responses
    originate in this SDK conversation and carry provider signatures.
    """
    offset = sum(msg.role == "assistant" for msg in request.messages) - sum(isinstance(m, pai.ModelResponse) for m in live)
    if offset < 0:
        raise ValueError("Native response history exceeds the projected transcript")
    native = _live_parts(live)
    result = []
    # Preserve the native compaction marker and its provenance. Providers send
    # history from this marker onwards, so it must precede all retained turns.
    pending = [request.compaction] if getattr(request, "compaction", None) is not None else []
    for msg in request.messages:
        if msg.role == "assistant":
            if pending:
                result.append(pai.ModelRequest(parts=pending))
                pending = []
            if offset:
                result.append(pai.ModelResponse(parts=[pai.TextPart(msg.text)]))
                offset -= 1
            else:
                result.append(_retained_response(native))
        elif msg.role == "tool":
            pending.append(_bounded_receipt(next(native, None), msg))
        elif msg.role == "system":
            pending.append(pai.SystemPromptPart(msg.text))
        elif msg.role == "user":
            pending.append(pai.UserPromptPart(_content(msg)))
    if next(native, None) is not None:
        raise ValueError("Unconsumed native history after projection")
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
    return TurnMessage(role="user", content=blocks, context_source=source)


def _feedback(part):
    if part.outcome == "success":
        if isinstance(part.metadata, LocalResult):
            receipt = part.metadata.message
            # A Harness guard or compactor can replace only part of a
            # multimodal return while leaving our original metadata intact.
            # Preserve the local delivery artifact, never restore removed input.
            if part.content == _content(receipt):
                return [receipt]
            text, extra = part.model_response_str_and_user_content()
            result = [receipt.model_copy(update={"content": text})]
        else:
            text, extra = part.model_response_str_and_user_content()
            result = [TurnMessage(role="tool", content=text, name=part.tool_name, tool_call_id=part.tool_call_id)]
        if extra:
            result.append(_prompt_message(extra, "harness"))
        return result
    # Validation retries may enumerate hidden tools or contain raw arguments.
    return [TurnMessage(role="tool", content="工具不可用或参数不合法，请核对本轮可用工具。", name=part.tool_name,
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
    return TurnMessage(
        role="assistant", id=uuid4().hex, content=blocks, tool_calls=calls,
        provider=system, finish_reason=response.finish_reason,
    )
