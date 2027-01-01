"""Versioned ACP metadata. Only JSON and explicitly typed binary fields cross the connection."""

from base64 import b64decode, b64encode
from dataclasses import replace
from typing import Literal
from uuid import uuid4

from acp.experimental.v2 import schema
from pydantic import AnyUrl, BaseModel, ConfigDict, TypeAdapter

from core.application.news.schemas import NewsPayload
from core.contracts.models import AgentArtifact
from core.contracts.recovery import GroupSources
from core.contracts.runtime import AgentRuntimeMedia, AgentRuntimeRequest, AgentRuntimeResult

META = "hyperbot.qq/v3"
LIMIT = 256 * 1024 * 1024
_REQUEST = TypeAdapter(AgentRuntimeRequest)
_RESULT = TypeAdapter(AgentRuntimeResult)
_INPUTS = ("image_inputs", "audio_inputs", "video_inputs")


class Grant(BaseModel):
    """Constructed by the host from the authorized turn, never from message content."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    profile: Literal["private", "group", "scheduled", "news", "chat"]
    input_text: str | None = None
    sources: GroupSources | None = None
    owner: bool = False
    wake: str | None = None
    prefix: Literal["", "ve", "vep"] = ""
    progress: bool = False
    attachments: tuple[str, ...] = ()


class MediaHints(BaseModel):
    """Only attributes without a native ACP equivalent go in block metadata."""

    model_config = ConfigDict(extra="forbid")
    kind: str | None = None
    name: str | None = None
    caption: str | None = None
    emoji_id: str | None = None
    channel: Literal["typed", "raw", "both"] = "both"


def _media_block(item: AgentArtifact, channel: str = "both") -> schema.ContentBlock:
    if item.path:
        raise ValueError("ACP cannot transfer peer-local paths")
    hints = MediaHints.model_validate({
        "kind": item.kind if item.kind not in ("image", "audio") or item.url else None,
        "name": item.name, "caption": item.caption, "emoji_id": item.emoji_id, "channel": channel,
    }).model_dump(exclude_defaults=True)
    meta = {META: hints} if hints else None
    if item.url:
        uri = AnyUrl(item.url)
        if uri.scheme not in ("http", "https") or item.data:
            raise ValueError("Expected a standalone HTTP(S) resource link")
        return schema.ResourceContentBlock(
            name=item.name or item.kind, uri=uri, mime_type=item.mime_type, field_meta=meta,
        )
    encoded = b64encode(item.data).decode("ascii")
    if item.kind == "image":
        return schema.ImageContentBlock(data=encoded, mime_type=item.mime_type, field_meta=meta)
    if item.kind == "audio":
        return schema.AudioContentBlock(data=encoded, mime_type=item.mime_type, field_meta=meta)
    return schema.EmbeddedResourceContentBlock(
        resource=schema.BlobResourceContents(uri=AnyUrl(uuid4().urn), blob=encoded, mime_type=item.mime_type),
        field_meta=meta,
    )


def _read_block(block, cls):
    hints = MediaHints.model_validate((block.field_meta or {}).get(META, {}))
    url = None
    if isinstance(block, (schema.ImageContentBlock, schema.AudioContentBlock)):
        kind, mime, encoded = block.type, block.mime_type, block.data
    elif isinstance(block, schema.EmbeddedResourceContentBlock) and isinstance(block.resource, schema.BlobResourceContents):
        mime, encoded = block.resource.mime_type or "", block.resource.blob
        kind = hints.kind or ("video" if mime.startswith("video/") else "file")
    elif isinstance(block, schema.ResourceContentBlock) and block.uri.scheme in ("http", "https"):
        kind, mime, encoded, url = hints.kind or "file", block.mime_type or "", "", str(block.uri)
    else:
        raise ValueError("Unsupported ACP media or unsafe URI")
    return cls(
        kind=kind, data=b64decode(encoded, validate=True), mime_type=mime, url=url,
        name=hints.name, caption=hints.caption, emoji_id=hints.emoji_id,
    ), hints.channel


def encode_request(request: AgentRuntimeRequest):
    if request.tool_overrides or request.output_schema not in (None, NewsPayload):
        raise ValueError("ACP cannot transfer executable tools or arbitrary schemas")
    data = _REQUEST.dump_python(request, mode="json", exclude={
        "prompt", "images", "audio", *_INPUTS, "tool_overrides", "output_schema",
    })
    data["schema"] = "news" if request.output_schema else None
    blocks: list[schema.ContentBlock] = [schema.TextContentBlock(text=request.prompt)]
    for kind, items, raw in (
        ("image", request.images, request.image_inputs),
        ("audio", request.audio, request.audio_inputs),
        ("video", (), request.video_inputs),
    ):
        shared = tuple(item.data for item in items) == raw
        blocks.extend(_media_block(item, "both" if shared else "typed") for item in items)
        if not shared:
            blocks.extend(_media_block(AgentArtifact(kind, value, f"{kind}/*"), "raw") for value in raw)
    return blocks, data


def decode_request(blocks, data: dict) -> AgentRuntimeRequest:
    data = dict(data)
    output = data.pop("schema")
    reserved = {"tool_overrides", "output_schema", "prompt", "images", "audio", *_INPUTS}
    if output not in (None, "news") or reserved & data.keys() or not blocks:
        raise ValueError("Invalid prompt metadata")
    text = []
    typed = {"image": [], "audio": []}
    raw = {"image": [], "audio": [], "video": []}
    for block in blocks:
        if isinstance(block, schema.TextContentBlock):
            text.append(block.text)
            continue
        item, channel = _read_block(block, AgentRuntimeMedia)
        if item.kind not in raw:
            raise ValueError("Unsupported prompt attachment")
        if channel != "raw" and item.kind in typed:
            typed[item.kind].append(item)
        if channel != "typed":
            raw[item.kind].append(item.data)
    return _REQUEST.validate_python(dict(
        data, prompt="".join(text), output_schema=NewsPayload if output else None,
        images=typed["image"], audio=typed["audio"], image_inputs=raw["image"],
        audio_inputs=raw["audio"], video_inputs=raw["video"],
    ))


def encode_result(result: AgentRuntimeResult):
    data = _RESULT.dump_python(result, mode="json", exclude={"text", "artifacts", "structured_output", "messages"})
    blocks: list[schema.ContentBlock] = []
    if result.text:
        blocks.append(schema.TextContentBlock(text=result.text))
    blocks.extend(_media_block(item) for item in result.artifacts)
    data["messages"] = [msg.model_dump(mode="json", exclude={"artifact"}) for msg in result.messages]
    if result.structured_output is not None:
        if not isinstance(result.structured_output, NewsPayload):
            raise TypeError("Unregistered output schema")
        data["structured_output"] = result.structured_output.model_dump(mode="json")
    return blocks, data


def decode_result(blocks, data: dict) -> AgentRuntimeResult:
    data = dict(data)
    if {"text", "artifacts"} & data.keys():
        raise ValueError("Unexpected content in result metadata")
    structured = data.pop("structured_output", None)
    text, artifacts = [], []
    for block in blocks:
        if isinstance(block, schema.TextContentBlock):
            text.append(block.text)
        else:
            artifacts.append(_read_block(block, AgentArtifact)[0])
    result = _RESULT.validate_python(dict(data, text="".join(text), artifacts=artifacts))
    return replace(result, structured_output=NewsPayload.model_validate(structured)) if structured is not None else result
