"""Keep native model blocks separate from typed local receipts."""

from collections.abc import Mapping
from dataclasses import replace
from typing import cast

from core.contracts import AgentArtifact
from core.media import MediaKind, detect_mime_type, inline_media_bytes, media_block_kind

_ARTIFACT_KINDS = frozenset({"image", "audio", "video", "file"})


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


def local_artifacts(values: object) -> tuple[AgentArtifact, ...]:
    """Only explicitly typed receipts can authorize delivery, including for local tools."""
    if isinstance(values, AgentArtifact):
        values = (values,)
    if not isinstance(values, (tuple, list)):
        return ()
    return tuple(
        item for value in values
        if isinstance(value, AgentArtifact) and (item := _normalize_artifact(value)) is not None
    )


def result_artifacts(result: Mapping[str, object]) -> tuple[AgentArtifact, ...]:
    return local_artifacts(result.get("artifacts"))
