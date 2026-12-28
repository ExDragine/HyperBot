"""Normalize trusted media only at model, local receipt and legacy result boundaries."""

import os
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import replace
from typing import Literal, cast

from utils.agent_protocol import AgentArtifact
from utils.media import MediaKind, detect_mime_type, inline_media_bytes, media_block_kind

_ARTIFACT_KINDS = frozenset({"image", "audio", "video", "file"})
_DEFAULT_NAMES = {
    "image": "image.png", "audio": "audio.mp3", "voice": "voice.wav", "video": "video.mp4", "file": "file.bin",
}


def media_artifact(
    kind: MediaKind | Literal["voice"],
    data: bytes | None = None,
    *,
    url: str | None = None,
    path: str | os.PathLike[str] | None = None,
    name: str | None = None,
    mime_type: str | None = None,
    caption: str | None = None,
) -> AgentArtifact | None:
    """Build a trusted tool receipt without importing a chat SDK or fetching media."""
    raw = bytes(data) if isinstance(data, (bytes, bytearray)) else b""
    if not raw and not url and not path:
        return None
    # Keep the filenames formerly assigned by the platform segment constructors.
    file_path = os.fsdecode(path) if path else None
    name = name or (os.path.basename(file_path) if file_path else _DEFAULT_NAMES[kind])
    media_kind: MediaKind = "audio" if kind == "voice" else kind
    return AgentArtifact(
        kind=media_kind,
        data=raw,
        mime_type=detect_mime_type(raw, kind=media_kind, declared_mime=mime_type, file_name=name),
        name=name,
        url=url,
        path=file_path,
        caption=caption,
    )


def _normalized_artifact_kind(value: object) -> MediaKind | None:
    kind = str(value or "").lower()
    if kind == "voice":
        kind = "audio"
    return cast(MediaKind, kind) if kind in _ARTIFACT_KINDS else None


def _mapping_source(block: Mapping[str, object]) -> tuple[str | None, str | None]:
    """Read a neutral URL/path source from standard or legacy content blocks."""

    block_type = str(block.get("type") or "")
    value: object = block.get("url")
    if value is None and block_type in {"image_url", "audio_url", "video_url", "input_image"}:
        value = block.get(block_type)
    if isinstance(value, Mapping):
        value = value.get("url")
    url = str(value) if isinstance(value, str) and value else None
    path_value = block.get("path")
    path = str(path_value) if isinstance(path_value, str) and path_value else None
    if url and url.startswith("data:"):
        url = None
    return url, path


def artifact_from_mapping(block: Mapping[str, object]) -> AgentArtifact | None:
    kind = media_block_kind(block) or _normalized_artifact_kind(block.get("kind"))
    if kind is None:
        return None
    decoded = inline_media_bytes(block)
    raw = bytes(decoded[0]) if decoded and decoded[0] else None
    if raw is None:
        raw_value = block.get("raw", block.get("data"))
        if isinstance(raw_value, (bytes, bytearray)) and raw_value:
            raw = bytes(raw_value)
    decoded_mime = decoded[1] if decoded else None
    url, path = _mapping_source(block)
    name_value = block.get("name") or block.get("filename")
    name = str(name_value) if isinstance(name_value, str) and name_value else None
    declared_mime = block.get("mime_type") or block.get("mimetype") or decoded_mime
    if raw is None and not url and not path:
        return None
    mime_type = detect_mime_type(
        raw or b"",
        kind=kind,
        declared_mime=str(declared_mime) if declared_mime else None,
        file_name=name,
    )
    return AgentArtifact(
        kind=kind,
        data=raw or b"",
        mime_type=mime_type,
        name=name,
        url=url,
        path=path,
    )


def _normalize_artifact(item: AgentArtifact) -> AgentArtifact | None:
    """Preserve the original receipt, including filenames and speech labels."""
    # Only typed receipts may carry emoji IDs. Model blocks and legacy
    # dictionaries must stay on the media-only path.
    if item.kind == "emoji":
        return item
    if (kind := _normalized_artifact_kind(item.kind)) is None:
        return None
    return item if item.kind == kind else replace(item, kind=kind)


def _segment_value(segment: object, *names: str) -> object:
    for name in names:
        value = getattr(segment, name, None)
        if value is not None:
            return value
    return None


def _artifact_from_segment(segment: object) -> AgentArtifact | None:
    """Convert a tool artifact segment without importing a platform SDK."""

    if isinstance(segment, AgentArtifact):
        return _normalize_artifact(segment)
    if isinstance(segment, Mapping):
        return artifact_from_mapping(segment)

    kind = _normalized_artifact_kind(_segment_value(segment, "kind", "type"))
    if kind is None:
        return None
    raw_value = _segment_value(segment, "raw", "data")
    raw = bytes(raw_value) if isinstance(raw_value, (bytes, bytearray)) and raw_value else None
    url_value = _segment_value(segment, "url")
    path_value = _segment_value(segment, "path")
    url = str(url_value) if isinstance(url_value, str) and url_value else None
    path = os.fsdecode(path_value) if isinstance(path_value, (str, os.PathLike)) and path_value else None
    if url and url.startswith("data:"):
        decoded = inline_media_bytes({"type": kind, "url": url})
        if decoded and decoded[0]:
            raw = bytes(decoded[0])
            url = None
            declared_mime = decoded[1]
        else:
            declared_mime = None
    else:
        declared_mime = _segment_value(segment, "mime_type", "mimetype")
    name_value = _segment_value(segment, "name", "filename")
    name = str(name_value) if isinstance(name_value, str) and name_value else None
    if raw is None and not url and not path:
        return None
    mime_type = detect_mime_type(
        raw or b"",
        kind=kind,
        declared_mime=str(declared_mime) if declared_mime else None,
        file_name=name,
    )
    return AgentArtifact(
        kind=kind,
        data=raw or b"",
        mime_type=mime_type,
        name=name,
        url=url,
        path=path,
    )


def _iter_tool_artifact_segments(value: object):
    """Yield media-like values from a legacy segment-shaped artifact.

    This intentionally relies only on the small segment protocol (``type``,
    ``raw``, ``url`` and friends), so a tool's historical segment container
    can cross the boundary without making Agent Core import or return a
    platform type.
    """

    if isinstance(value, (AgentArtifact, Mapping)):
        yield value
        return
    if isinstance(value, (str, bytes, bytearray)):
        return
    if isinstance(value, Iterable):
        for item in value:
            yield from _iter_tool_artifact_segments(item)
        return
    yield value


def legacy_artifacts(value: object) -> Iterator[AgentArtifact]:
    """Only a trusted local receipt or a pre-Artifact runtime result may use this adapter."""
    for segment in _iter_tool_artifact_segments(value):
        if (item := _artifact_from_segment(segment)) is not None:
            yield item


def result_artifacts(result: Mapping[str, object]) -> tuple[AgentArtifact, ...]:
    """Use one result channel, even when an older producer supplies both."""
    if "artifacts" not in result:
        return tuple(legacy_artifacts(result.get("uni_messages", ())))
    # A remote tool's ordinary dictionary is never a delivery instruction.
    values = result["artifacts"]
    if not isinstance(values, (tuple, list)):
        return ()
    return tuple(
        item for value in values
        if isinstance(value, AgentArtifact) and (item := _normalize_artifact(value)) is not None
    )
