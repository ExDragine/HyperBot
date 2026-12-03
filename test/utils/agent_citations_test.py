# ruff: noqa: S101

import pytest

from utils.agent_protocol import WebCitation
from utils.agents.citations import cited_message

SOURCE = "https://example.com/reports/(final)?a=1&b=2"
LINK = f"[报告]({SOURCE})"


@pytest.mark.parametrize(("before", "after", "expected"), [
    (f"结论。（{LINK}）", "后文", "结论。〔1〕后文"),
    (f"结论。({LINK}", ") 后文", "结论。〔1〕 后文"),
    (f"根据{LINK}", "可知", "根据报告〔1〕可知"),
    (f"使用 `{LINK}`。", "", f"使用 `{LINK}`。〔1〕"),
    (f"![图]({SOURCE})", "", f"![图]({SOURCE})〔1〕"),
    (f"原文见{LINK}。另一项结论。", "", f"原文见{LINK}。另一项结论。〔1〕"),
    ("参见[下载](https://example.com/download)", "", "参见[下载](https://example.com/download)〔1〕"),
])
def test_compact_only_the_link_at_the_cited_position(before, after, expected):
    message = {"content": before + after, "additional_kwargs": {"annotations": [
        {"type": "url_citation", "url_citation": {"end_index": len(before), "url": SOURCE, "title": "出处"}},
    ]}}
    assert cited_message(message) == (expected, (WebCitation("出处", SOURCE),))


def test_offsets_still_address_original_text_after_compacting_multiple_links():
    urls = (SOURCE, "https://example.org/news", SOURCE)
    claims = [f"结论。([出处]({url}))" for url in urls]
    text = "".join(claims)
    annotations = []
    end = 0
    for claim, url in zip(claims, urls, strict=True):
        end += len(claim)
        annotations.append({"type": "url_citation", "url": url, "start_index": end - len(claim), "end_index": end})
    message = {"content": [{"type": "output_text", "text": text, "annotations": annotations[::-1]}]}
    body, sources = cited_message(message)
    assert body == "结论。〔1〕结论。〔2〕结论。〔1〕"
    assert [source.url for source in sources] == list(urls[:2])
