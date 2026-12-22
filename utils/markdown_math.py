"""Shared CommonMark parser for message text and validated rich prose."""

from __future__ import annotations

import html
import re
from bisect import bisect_left
from collections import defaultdict

from markdown_it import MarkdownIt
from markdown_it.rules_block import StateBlock
from markdown_it.rules_inline import StateInline

_DELIMITERS = {"$": "$", "$$": "$$", r"\(": r"\)", r"\[": r"\]"}
_TEX_MARKER = re.compile(r"\\[\s\S]|[${}]")


def _math_ranges(source: str) -> dict[int, int]:
    """Index unescaped delimiters at the same TeX brace depth once per inline block."""
    closing = defaultdict(list)
    opening = []
    depth = 0
    for match in _TEX_MARKER.finditer(source):
        marker = match[0]
        pos = match.start()
        if marker == "{":
            depth += 1
        elif marker == "}":
            depth -= 1
        elif marker in {"$", r"\)", r"\]"}:
            closing[depth, marker].append(pos)
        if marker == "$" and source.startswith("$$", pos):
            marker = "$$"
            closing[depth, marker].append(pos)
        if marker in _DELIMITERS:
            opening.append((pos, depth, marker))

    ranges = {}
    for start, depth, marker in opening:
        ends = closing[depth, _DELIMITERS[marker]]
        index = bisect_left(ends, start + len(marker))
        if index < len(ends):
            ranges[start] = ends[index] + len(marker)
    return ranges


def _inline_math(state: StateInline, silent: bool) -> bool:
    start = state.pos
    if state.src[start] != "$" and not state.src.startswith((r"\(", r"\["), start):
        return False
    ranges = vars(state).get("_hyperbot_math_ranges")
    if ranges is None:
        ranges = vars(state)["_hyperbot_math_ranges"] = _math_ranges(state.src)
    end = ranges.get(start)
    if end is None or end > state.posMax:
        return False
    if not silent:
        token = state.push("hyperbot_math", "", 0)
        token.content = state.src[start:end]
    state.pos = end
    return True


def _block_math(state: StateBlock, start: int, end: int, silent: bool) -> bool:
    if state.is_code_block(start):
        return False
    marker = state.src[state.bMarks[start] + state.tShift[start] : state.eMarks[start]].rstrip()
    if marker not in {"$$", r"\["}:
        return False
    for line in range(start + 1, end):
        if not state.isEmpty(line) and state.sCount[line] < state.blkIndent:
            return False
        content = state.src[state.bMarks[line] + state.tShift[line] : state.eMarks[line]].rstrip()
        if content == _DELIMITERS[marker]:
            if not silent:
                token = state.push("hyperbot_math", "", 0)
                token.block = True
                token.map = [start, line + 1]
                token.content = state.getLines(start, line + 1, state.blkIndent, False).strip()
                state.line = line + 1
            return True
        if _DELIMITERS[marker] in content or content == marker:
            # A closer next to prose belongs to the inline rule. Do not
            # consume the opening delimiter of a subsequent display block.
            return False
    return False


def message_markdown() -> MarkdownIt:
    md = MarkdownIt("commonmark", {"html": False}).enable(["table", "strikethrough"])
    md.inline.ruler.before("escape", "hyperbot_math", _inline_math)
    md.block.ruler.before("fence", "hyperbot_math", _block_math, {"alt": ["paragraph", "reference", "blockquote", "list"]})

    def render(_renderer, tokens, index, options, env):
        token = tokens[index]
        content = html.escape(token.content)
        formula = f'<span class="md-tex">{content}</span>'
        return f"<p>{formula}</p>\n" if token.block else formula

    md.add_render_rule("hyperbot_math", render)
    return md
