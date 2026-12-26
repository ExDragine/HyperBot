# ruff: noqa: S101

from unittest.mock import AsyncMock

import pytest
from pydantic_ai import messages as pai

from utils.agent_protocol import WebCitation
from utils.agents.citations import cited_message, wants_web_citations
from utils.agents.pydantic_messages import _project
from utils.decision import DecisionResult, LLMDecisionProvider

SOURCE = "https://example.com/reports/(final)?a=1&b=2"
LINK = f"[报告]({SOURCE})"


def test_native_content_keeps_text_and_groups_web_sources_by_character_offset():
    claim = f"🛰️查阅{LINK}"
    second = "https://example.org/news"
    part = pai.TextPart(claim + "可知。", citations=[
        pai.Citation([
            pai.WebCitationSource(SOURCE, title=" 报告\n标题 ", excerpts=["private quote"]),
            pai.DocumentCitationSource(document_id="remote-file", excerpts=["private quote"]),
            pai.WebCitationSource(second),
        ], anchor=pai.ContentCitationAnchor(start=2, end=len(claim))),
    ])
    again = pai.TextPart("补充", citations=[pai.Citation([pai.WebCitationSource(SOURCE)])])
    message = _project(pai.ModelResponse(parts=[part, again]), "google")
    assert cited_message(message) == (
        f"{claim}〔1〕〔2〕可知。\n补充〔1〕", (WebCitation("报告 标题", SOURCE), WebCitation("", second)),
    )
    assert cited_message(message, numbered=False)[0] == f"{claim}可知。\n补充"
    assert "private quote" not in message.model_dump_json()
    assert "remote-file" not in message.model_dump_json()


def test_native_marker_wins_over_raw_offsets_and_preserves_other_annotations():
    file = {"type": "container_file_citation", "container_id": "cn_current", "file_id": "cfile_report"}
    extra = "https://example.org/extra"
    annotations = [
        {"type": "url_citation", "url": SOURCE, "end_index": 1},
        {"type": "url_citation", "url": extra, "end_index": 6},
        file,
    ]
    part = pai.TextPart("甲🪐[9]乙", provider_name="openai", provider_details={"annotations": annotations}, citations=[
        pai.Citation([pai.WebCitationSource(SOURCE, title="原生")], anchor=pai.MarkerCitationAnchor(start=2, end=5)),
    ])
    message = _project(pai.ModelResponse(parts=[part]), "openai")
    assert cited_message(message) == ("甲🪐〔1〕乙〔2〕", (WebCitation("原生", SOURCE), WebCitation("", extra)))
    assert cited_message(message, numbered=False)[0] == "甲🪐乙"
    assert message.blocks[0]["annotations"] == annotations


def test_native_invalid_sources_and_out_of_range_marker_do_not_delete_text():
    part = pai.TextPart("正文", citations=[
        pai.Citation([
            pai.WebCitationSource("file:///tmp/example"),
            pai.WebCitationSource("https://user@example.org/news"),
            pai.DocumentCitationSource(document_id=SOURCE),
        ], anchor=pai.MarkerCitationAnchor(start=0, end=1)),
        pai.Citation([pai.WebCitationSource(SOURCE)], anchor=pai.MarkerCitationAnchor(start=1, end=99)),
    ])
    message = _project(pai.ModelResponse(parts=[part]), "openai")
    assert cited_message(message) == ("正文〔1〕", (WebCitation("", SOURCE),))
    assert cited_message(message, numbered=False)[0] == "正文"


@pytest.mark.parametrize("native", [None, 1, [{}], [None], [{"sources": [None]}]])
def test_malformed_native_groups_keep_text_and_legacy_citations(native):
    block = {"text": "正文", "native_citations": native, "annotations": [{"type": "url_citation", "url": SOURCE}]}
    assert cited_message({"content": [block]}) == ("正文〔1〕", (WebCitation("", SOURCE),))


def test_deepseek_interleaved_raw_evidence_keeps_matching_native_anchors_without_mutating_replay():
    evidence = {"type": "web_search_tool_result", "content": [{"snippet": "evidence"}]}
    raw = [{"type": "text", "text": "甲"}, evidence, {"type": "text", "text": "乙丙"}]
    citation = pai.Citation([pai.WebCitationSource(SOURCE)], anchor=pai.ContentCitationAnchor(start=0, end=1))
    response = pai.ModelResponse(
        parts=[pai.TextPart("甲"), pai.TextPart("乙丙", citations=[citation])],
        provider_name="anthropic", provider_details={"deepseek_content": raw},
    )
    message = _project(response, "anthropic")
    assert cited_message(message) == ("甲乙〔1〕丙", (WebCitation("", SOURCE),))
    assert message.blocks[1] == evidence
    assert raw[2] == {"type": "text", "text": "乙丙"}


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
    message = {"content": before + after, "annotations": [
        {"type": "url_citation", "url_citation": {"end_index": len(before), "url": SOURCE, "title": "出处"}},
    ]}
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


@pytest.mark.parametrize("marker", ["〔1〕", "\ue200cite\ue202turn0search0\ue201"])
def test_annotated_inline_marker_is_rendered_once_or_omitted(marker):
    claim = f"事实。({LINK}){marker}"
    message = {"content": [{"type": "text", "text": claim + "后文", "annotations": [
        {"type": "url_citation", "url": SOURCE, "end_index": len(claim)},
    ]}]}
    assert cited_message(message, numbered=False)[0] == "事实。后文"
    assert cited_message(message, numbered=True)[0] == "事实。〔1〕后文"


def test_uncited_body_compacts_links_beyond_the_source_list_limit():
    parts = []
    for index in range(10):
        url = f"https://example.com/{index}"
        claim = f"事实。([出处]({url}))"
        parts.append({"type": "text", "text": claim, "annotations": [
            {"type": "url_citation", "url": url, "end_index": len(claim)},
        ]})
    text, sources = cited_message({"content": parts}, numbered=False)
    assert text == "\n".join(["事实。"] * 10)
    assert len(sources) == 8


def test_default_preserves_a_link_when_it_is_the_entire_answer():
    message = {"content": [{"type": "text", "text": LINK, "annotations": [
        {"type": "url_citation", "url": SOURCE, "end_index": len(LINK)},
    ]}]}
    assert cited_message(message, numbered=False)[0] == LINK
    native = pai.TextPart(LINK, citations=[
        pai.Citation([pai.WebCitationSource(SOURCE)], anchor=pai.MarkerCitationAnchor(start=0, end=len(LINK))),
    ])
    assert cited_message(_project(pai.ModelResponse(parts=[native]), "openai"), numbered=False)[0] == LINK


@pytest.mark.parametrize(("prompt", "expected"), [
    ("帮我联网核实一下", False), ("请标注来源。", True), ("Please cite your sources!", True),
    ("把下载链接发我", False),
])
async def test_simple_citation_preference_is_local(monkeypatch, prompt, expected):
    decide = AsyncMock()
    monkeypatch.setattr(LLMDecisionProvider, "decide", decide)
    assert await wants_web_citations(prompt) is expected
    decide.assert_not_awaited()


@pytest.mark.parametrize(("prompt", "choice"), [
    ("查一下今天的公告，并给每个结论附上出处", "show"),
    ("解释一下引用标记是什么，不要标注来源", "omit"),
    ("请复述这句话：请标注来源", "omit"),
])
async def test_citation_decision_reads_the_whole_request(monkeypatch, prompt, choice):
    decision = DecisionResult({"show_citations": {"type": "choice", "choice": choice}}, "test", 0)
    decide = AsyncMock(return_value=decision)
    monkeypatch.setattr(LLMDecisionProvider, "decide", decide)
    assert await wants_web_citations(prompt) is (choice == "show")
    assert decide.await_args.args[0] == prompt


async def test_unavailable_citation_decision_defaults_to_plain_body(monkeypatch):
    monkeypatch.setattr(LLMDecisionProvider, "decide", AsyncMock(side_effect=TimeoutError()))
    assert not await wants_web_citations("这条回复请使用参考文献")
