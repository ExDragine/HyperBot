"""Render native web citations and legacy annotations for QQ delivery."""

import logging
import re
from collections.abc import Collection, Iterator, Mapping
from dataclasses import dataclass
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
    r"脚标|上标|编号|\b(?:cit(?:e|ing|ations?)|sources?|references?|footnotes?|bibliograph\w*|attribution)\b", re.IGNORECASE,
)
_DIRECT_REQUEST = re.compile(
    r"(?:请你?|麻烦)?(?:标注|标明|注明|列出|附上|提供|给出|带上|加上|使用|保留)"
    r"(?:来源|出处|引用(?:标记|编号)?|参考(?:来源|资料|文献))|"
    r"(?:please\s+)?(?:cite\s+(?:your|the)\s+sources|(?:include|provide|add|list)\s+"
    r"(?:your\s+|the\s+)?(?:sources|references|citations))", re.IGNORECASE,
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


def _text_blocks(content: Any) -> Iterator[tuple[str, Mapping]]:
    if isinstance(content, str):
        yield content, {}
    elif isinstance(content, list):
        for block in content:
            yield from _text_blocks(block)
    elif isinstance(content, Mapping):
        kind = content.get("type")
        if kind in (None, "text", "output_text") and isinstance(text := content.get("text"), str):
            yield text, content
        elif kind in (None, "message"):
            yield from _text_blocks(content.get("content"))


def _web_citation(details: Any) -> WebCitation | None:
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


@dataclass(frozen=True, slots=True)
class _Reference:
    source: WebCitation
    end: int
    # A native marker replaces [replace_from:end]. Content and unanchored
    # sources insert at end. Only legacy annotations need marker detection.
    replace_from: int | None = None


def _native_references(text: str, native: Any) -> Iterator[_Reference]:
    if not isinstance(native, (list, tuple)):
        return
    for citation in native:
        if not isinstance(citation, Mapping) or not isinstance(citation.get("sources"), (list, tuple)):
            continue
        end = replace_from = len(text)
        if isinstance(anchor := citation.get("anchor"), Mapping):
            left, right = anchor.get("start"), anchor.get("end")
            if type(left) is int and type(right) is int and 0 <= left < right <= len(text):
                end = right
                replace_from = left if anchor.get("kind") == "marker" else end
        for item in citation["sources"]:
            if isinstance(item, Mapping) and item.get("kind") == "web" and (source := _web_citation(item)):
                yield _Reference(source, end, replace_from)


def _references(text: str, block: Mapping) -> Iterator[_Reference]:
    native_urls = set()
    for ref in _native_references(text, block.get("native_citations")):
        native_urls.add(ref.source.url)
        yield ref

    annotations = block.get("annotations") or block.get("citations")
    if not isinstance(annotations, (list, tuple)):
        return
    for annotation in annotations:
        if not isinstance(annotation, Mapping) or annotation.get("type") not in (
            "url_citation", "citation", "web_search_result_location",
        ):
            continue
        source = _web_citation(annotation.get("url_citation", annotation))
        if source and source.url not in native_urls:
            yield _Reference(source, _citation_offset(annotation, text))


def _message_text_blocks(message: Any) -> Iterator[tuple[str, Mapping]]:
    if isinstance(message, Mapping):
        content, annotations = message.get("content"), message.get("annotations")
    else:
        content, annotations = getattr(message, "content", None), None
    blocks = _text_blocks(content)
    if annotations:
        yield "".join(text for text, _ in blocks), message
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


def _body_before_reference(
    text: str, start: int, end: int, group: list[_Reference], urls: Collection[str], *, numbered: bool,
) -> tuple[str, int]:
    positions = [ref.replace_from for ref in group if ref.replace_from is not None]
    if not positions:
        if not urls:
            return "", start
        return _text_before_marker(text, start, end, urls, numbered=numbered)
    stop = min(positions)
    if not numbered and start == 0 and stop < end and not text[:stop].strip() and not text[end:].strip():
        # A sole link can be the requested answer even with a marker anchor.
        stop = end
    return text[start:stop], end


def cited_message(message: Any, *, numbered: bool = True) -> tuple[str, tuple[WebCitation, ...]]:
    sources: list[WebCitation] = []
    numbers: dict[str, int] = {}
    parts: list[str] = []
    for text, block in _message_text_blocks(message):
        by_offset: dict[int, list[_Reference]] = {}
        for ref in _references(text, block):
            by_offset.setdefault(ref.end, []).append(ref)
        start = 0
        segments = []
        for end, group in sorted(by_offset.items()):
            urls = {}
            for ref in group:
                url = ref.source.url
                if url not in numbers and len(sources) < _MAX_CITATIONS:
                    sources.append(ref.source)
                    numbers[url] = len(sources)
                if not numbered or url in numbers:
                    urls[url] = numbers.get(url, 0)
            # Even after the source list fills, discard native markers that
            # would otherwise point at unrelated or missing source numbers.
            body, start = _body_before_reference(text, start, end, group, urls, numbered=numbered)
            segments.append(body)
            if numbered:
                segments.extend(f"〔{number}〕" for number in urls.values())
        parts.append("".join(segments) + text[start:])
    provider = message.get("provider") if isinstance(message, Mapping) else getattr(message, "provider", None)
    separator = "" if provider == "anthropic" else "\n"
    return separator.join(parts), tuple(sources)
