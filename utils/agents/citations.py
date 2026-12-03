"""Render web annotations as plain prose or explicitly requested references."""

import logging
import re
from collections.abc import Collection, Iterator, Mapping
from typing import Any
from urllib.parse import urlsplit

from markdown_it.helpers import parseLinkDestination

from utils.agent_protocol import WebCitation

_MAX_CITATIONS = 8
_LINK_LABEL = re.compile(r"(?<![!\\])\[([^\[\]\n]*)\]$")
_CLOSING_PAREN = {"(": ")", "（": "）"}
_NATIVE_MARKER = re.compile(r"(?:\ue200cite(?:\ue202[^\ue200-\ue202\s]+)+\ue201|〔[1-9]\d*〕)$")
_REQUEST_TOPIC = re.compile(
    r"引用|引证|引證|出处|出處|来源|來源|参考|參考|引文|脚注|註腳|注脚|依据|依據|文献|文獻|信源|援引|"
    r"脚标|上标|编号|\b(?:cit(?:e|ing|ations?)|sources?|references?|footnotes?|bibliograph\w*|attribution)\b", re.I,
)
_DIRECT_REQUEST = re.compile(
    r"(?:请你?|麻烦)?(?:标注|标明|注明|列出|附上|提供|给出|带上|加上|使用|保留)"
    r"(?:来源|出处|引用(?:标记|编号)?|参考(?:来源|资料|文献))|"
    r"(?:please\s+)?(?:cite\s+(?:your|the)\s+sources|(?:include|provide|add|list)\s+"
    r"(?:your\s+|the\s+)?(?:sources|references|citations))", re.I,
)
_CITATION_QUESTION = {
    "show_citations": {
        "type": "choice",
        "choices": ["show", "omit"],
        "instructions": (
            "仅当用户明确要求本次回答提供引证、标注来源或给出参考出处时选择 show。"
            "仅要求联网核实、下载地址、解释术语、复述示例或引用聊天消息均为 omit。"
            "用户明确不要编号或只要链接时选择 omit。以用户对这次回答的最终要求为准。"
        ),
    },
}


async def wants_web_citations(user_text: str) -> bool:
    """Resolve the current speaker's preference for a reply that has web sources."""
    if not _REQUEST_TOPIC.search(user_text):
        return False
    if _DIRECT_REQUEST.fullmatch(user_text.strip().rstrip("。.!！?？")):
        return True
    from utils.decision import LLMDecisionProvider

    try:
        result = await LLMDecisionProvider(max_retries=0, timeout=5).decide(user_text, _CITATION_QUESTION)
        return result.answers["show_citations"].get("choice") == "show"
    except Exception:
        logging.getLogger(__name__).warning("引用格式判断失败，本轮使用普通正文")
        return False


def _text_blocks(content: Any) -> Iterator[tuple[str, Any]]:
    if isinstance(content, str):
        yield content, ()
    elif isinstance(content, list):
        for block in content:
            yield from _text_blocks(block)
    elif isinstance(content, Mapping):
        kind = content.get("type")
        if kind in (None, "text", "output_text") and isinstance(text := content.get("text"), str):
            yield text, content.get("annotations") or content.get("citations", ())
        elif kind in (None, "message"):
            yield from _text_blocks(content.get("content"))


def _web_citation(annotation: Any) -> WebCitation | None:
    if not isinstance(annotation, Mapping) or annotation.get("type") not in (
        "url_citation", "citation", "web_search_result_location",
    ):
        return None
    details = annotation.get("url_citation", annotation)
    if not isinstance(details, Mapping) or not isinstance(url := details.get("url"), str):
        return None
    if not 0 < len(url) <= 1500 or any(char.isspace() or not char.isprintable() for char in url):
        return None
    try:
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None:
            return None
    except ValueError:
        return None
    title = details.get("title")
    return WebCitation(" ".join(title.split())[:160] if isinstance(title, str) else "", url)


def _citation_offset(annotation, text: str) -> int:
    details = annotation.get("url_citation", annotation)
    offset = details.get("end_index", annotation.get("end_index"))
    if type(offset) is int and 0 < offset <= len(text):
        return offset
    cited_text = details.get("cited_text")
    return len(cited_text) if isinstance(cited_text, str) and cited_text and text.startswith(cited_text) else len(text)


def _message_text_blocks(message: Any) -> Iterator[tuple[str, Any]]:
    if isinstance(message, Mapping):
        content, extra = message.get("content"), message.get("additional_kwargs", {})
    else:
        content, extra = getattr(message, "content", None), getattr(message, "additional_kwargs", {})
    # Chat Completions puts citations beside the full text, including when it
    # streams the text in several chunks. Responses carries them on text blocks.
    annotations = extra.get("annotations") if isinstance(extra, Mapping) else None
    blocks = _text_blocks(content)
    if annotations:
        yield "".join(text for text, _ in blocks), annotations
    else:
        yield from blocks


def _text_before_marker(text: str, start: int, end: int, cited_urls: Collection[str], *, numbered: bool) -> tuple[str, int]:
    """Compact a Markdown link only when its destination and annotation position agree."""
    next_start = end
    segment = text[start:end]
    if marker := _NATIVE_MARKER.search(segment):
        end = start + marker.start()
        segment = segment[:marker.start()]
    separator = segment.rfind("](")
    if separator < 0 or not (label := _LINK_LABEL.search(segment, 0, separator + 1)):
        return segment, next_start
    destination = parseLinkDestination(text, start + separator + 2, end)
    if not destination.ok or destination.str not in cited_urls or text[destination.pos : destination.pos + 1] != ")":
        return segment, next_start

    link_end = destination.pos + 1
    prefix = segment[:label.start()]
    closing = _CLOSING_PAREN.get(prefix[-1:])
    if closing and text.startswith(closing, link_end) and end in (link_end, link_end + 1):
        return prefix[:-1], max(next_start, link_end + 1)
    if end >= link_end and text[link_end:end] in ("", ")", "）"):
        if not numbered and start == 0 and not prefix.strip() and not text[next_start:].strip():
            # A standalone link may itself be the requested answer.
            return segment, next_start
        name = label[1] if label[1] != destination.str else ""
        return prefix + name + text[link_end:end], next_start
    return segment, next_start


def cited_message(message: Any, *, numbered: bool = True) -> tuple[str, tuple[WebCitation, ...]]:
    sources: list[WebCitation] = []
    numbers: dict[str, int] = {}
    parts: list[str] = []
    for text, annotations in _message_text_blocks(message):
        references = []
        for annotation in annotations if isinstance(annotations, (list, tuple)) else ():
            if (source := _web_citation(annotation)) is not None:
                references.append((_citation_offset(annotation, text), source))
        by_offset: dict[int, dict[str, int]] = {}
        for end, source in sorted(references, key=lambda item: item[0]):
            if source.url not in numbers and len(sources) < _MAX_CITATIONS:
                sources.append(source)
                numbers[source.url] = len(sources)
            if not numbered or source.url in numbers:
                by_offset.setdefault(end, {})[source.url] = numbers.get(source.url, 0)
        start = 0
        segments = []
        for end, urls in by_offset.items():
            body, start = _text_before_marker(text, start, end, urls, numbered=numbered)
            segments.append(body)
            if numbered:
                segments.extend(f"〔{number}〕" for number in urls.values())
        parts.append("".join(segments) + text[start:])
    metadata = message.get("response_metadata", {}) if isinstance(message, Mapping) else getattr(message, "response_metadata", {})
    separator = "" if metadata.get("model_provider") == "anthropic" else "\n"
    return separator.join(parts), tuple(sources)
