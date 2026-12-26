"""Project the bounded QQ transcript into a native provider request.

Provider responses stay intact for subsequent tool rounds. The separate QQ
projection is used for delivery, quotas, citations and progress only.
"""

from dataclasses import asdict, dataclass, replace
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


@dataclass(kw_only=True)
class _InputPrompt(pai.UserPromptPart):
    """Let the SDK prepare text without decoding attachments ahead of the QQ budget."""

    index: int

    @classmethod
    def from_message(cls, index, message):
        content = message.content
        if isinstance(content, list):
            # Keep one slot per original block, including unsupported or malformed media.
            content = [
                block if isinstance(block, str) else block["text"]
                if isinstance(block, dict) and isinstance(block.get("text"), str) else ""
                for block in content
            ]
        return cls(content, index=index)

    def budget_view(self, messages):
        message = messages[self.index]
        content = self.content
        if isinstance(message.content, list):
            content = [
                text if isinstance(block, str) else {**block, "text": text}
                if isinstance(block, dict) and isinstance(block.get("text"), str) else block
                for block, text in zip(message.content, content, strict=True)
            ]
        return message.model_copy(update={"content": content})


def prepare_inputs(messages, request):
    """Expand Agent.run's text prompt before the provider frames and escapes the input."""
    if not request or not request.messages:
        return messages
    for index, message in enumerate(messages):
        if not isinstance(message, pai.ModelRequest):
            continue
        for offset, part in enumerate(message.parts):
            # QQ history has its own typed parts. Only the current prompt is a
            # plain UserPromptPart at this stage, before SDK context rendering.
            if type(part) is not pai.UserPromptPart:
                continue
            sources = [
                _InputPrompt.from_message(i, item) if item.role == "user" else None
                for i, item in enumerate(request.messages)
            ]
            *prior, current = _messages(request, sources)
            parts = [*message.parts[:offset], *current.parts, *message.parts[offset + 1:]]
            return [*messages[:index], *prior, replace(message, parts=parts), *messages[index + 1:]]
    return messages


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


def _bounded_receipt(part, msg):
    if not isinstance(part, pai.ToolReturnPart) or (part.tool_name, part.tool_call_id) != (msg.name, msg.tool_call_id):
        raise ValueError("Tool receipt does not match the retained SDK history")
    # Keep typed tool kind, call identity, retry and deferred approval
    # provenance. Only the sanitized, media-budgeted content may be sent.
    outcome = "failed" if msg.status == "error" and part.outcome == "success" else part.outcome
    if outcome == "success" and part.tool_kind and isinstance(part.content, dict):
        text, media = part.model_response_str_and_user_content()
        if not media and msg.content == text:
            # Typed SDK results (e.g. load_capability) retain their structured payload.
            return replace(part, metadata=None)
    return replace(part, content=_content(msg), outcome=outcome, metadata=None)


def _messages(request, sources=()):
    """Prepend approved QQ turns and apply media edits without rematching the SDK history."""
    deltas = (pai.ToolAvailabilityDeltaPart, pai.ModelSettingsDeltaPart)
    prior = len(request.messages) - sum(not isinstance(source, deltas) for source in sources)
    if prior < 0:
        raise ValueError("Media policy dropped a native message")
    result = []
    pending = [request.compaction] if getattr(request, "compaction", None) is not None else []
    messages = iter(request.messages)
    for source in [None] * prior + list(sources):
        if isinstance(source, deltas):
            pending.append(source)
            continue
        msg = next(messages)
        if isinstance(source, pai.ModelResponse) or msg.role == "assistant":
            if pending:
                result.append(pai.ModelRequest(parts=pending))
                pending = []
            result.append(source if source is not None else pai.ModelResponse(parts=[pai.TextPart(msg.text)]))
        elif msg.role == "tool":
            pending.append(_bounded_receipt(source, msg))
        elif msg.role == "system":
            pending.append(replace(source, content=msg.text) if isinstance(source, pai.SystemPromptPart)
                           else pai.SystemPromptPart(msg.text))
        elif isinstance(source, _InputPrompt):
            pending.append(source)
        elif msg.role == "user":
            content = _content(msg)
            pending.append(replace(source, content=content) if isinstance(source, pai.UserPromptPart)
                           else pai.UserPromptPart(content))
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


def _text_block(part: pai.TextPart) -> dict:
    details = part.provider_details or {}
    # Container files and compatible gateways still need the original annotations.
    annotations = details.get("annotations") or details.get("citations") or []
    block = {"type": "text", "text": part.content, "annotations": annotations}
    if part.citations:
        # Keep the SDK's groups and character offsets without copying excerpts
        # or provider document IDs into the normalized citations.
        block["native_citations"] = [
            {
                "anchor": asdict(citation.anchor) if citation.anchor else None,
                "sources": [
                    {"kind": source.kind, "url": source.url, "title": source.title}
                    if isinstance(source, pai.WebCitationSource) else {"kind": source.kind}
                    for source in citation.sources
                ],
            }
            for citation in part.citations
        ]
    return block


def _deepseek_blocks(raw, blocks):
    # DeepSeek Messages interleaves raw search evidence and text. Only
    # transfer SDK anchors to the corresponding unchanged text part.
    texts = (block for block in blocks if block["type"] == "text")
    for block in raw:
        if block["type"] == "text":
            projected = next(texts, None)
            if projected and projected["text"] == block.get("text") and "native_citations" in projected:
                block = {**block, "native_citations": projected["native_citations"]}
            yield block
        elif block["type"] in {"server_tool_use", "web_search_tool_result", "web_fetch_tool_result"}:
            yield block


def _project(response, system):
    blocks = []
    calls = []
    web = {}
    for part in response.parts:
        if isinstance(part, pai.TextPart):
            blocks.append(_text_block(part))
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
        blocks = list(_deepseek_blocks(raw, blocks))
    return TurnMessage(
        role="assistant", id=uuid4().hex, content=blocks, tool_calls=calls,
        provider=system, finish_reason=response.finish_reason,
    )
