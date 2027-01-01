# ruff: noqa: S101

import json

import pytest
from bs4 import BeautifulSoup

from core.infrastructure.rendering.message_catalog import build_catalog
from core.infrastructure.rendering.message_surface import compile_message
from core.runtime.citations import cited_message


def test_mixed_message_is_one_ordered_surface_with_local_render_assets():
    markdown = (
        '# 前言\n\n> ::card{title="方案" color="blue" footer="附注"}\n> 内容 **甲**\n> ::\n\n| 结果 |\n| --- |\n| 乙 |'
    )
    document = compile_message(markdown)
    surface = document.message()["createSurface"]
    catalog = build_catalog()
    assert surface["catalogId"] == catalog["catalogId"]
    assert compile_message(markdown).surface_id != surface["surfaceId"]
    by_id = {n["id"]: n for n in surface["components"]}
    assert len(by_id) == len(surface["components"])
    assert {n["component"] for n in by_id.values()} <= catalog["components"].keys()
    assert [by_id[k]["component"] for k in by_id["root"]["children"]] == ["Markdown", "MarkdownGroup", "Markdown"]
    card = next(n for n in by_id.values() if n["component"] == "Card")
    assert card["color"] == "blue"
    prose = by_id[card["children"][0]]
    assert prose["text"] == "内容 **甲**"
    assert "rendered" not in prose and "<strong>甲</strong>" in document.assets[prose["id"]]["rendered"]
    text = document.text()
    positions = [text.index(s) for s in ("前言", "方案", "内容 甲", "附注", "结果", "乙")]
    assert positions == sorted(positions)


def test_steps_and_fences_have_readable_text_and_invalid_blocks_stay_copyable():
    doc = compile_message(
        '::steps\n1. **安装**\n2. 运行 `hello`\n::\n\n```stats\n{"items":[{"label":"分数","value":"0"}]}\n```\n\n```chart\noops\n```'
    )
    text = doc.text()
    assert all(word in text for word in ("安装", "运行 hello", "分数", "0", "oops"))
    assert all(word not in text for word in ("::steps", '"items"', "createSurface"))
    steps = next(n for n in doc.components if n["component"] == "Steps")
    assert len(steps["children"]) == 2


@pytest.mark.parametrize("numbered", [False, True])
def test_citations_survive_both_projections_as_requested(numbered):
    url = "https://tech.ifeng.com/c/8xSXpkNB7YG"
    claim = f"大肥鱼是大家对 DeepSeek 的爱称。([tech.ifeng.com]({url}))〔1〕"
    message = {
        "content": [
            {
                "type": "text",
                "text": claim + "你之前还说她更可爱来着。",
                "annotations": [
                    {"type": "url_citation", "url": url, "end_index": len(claim)},
                ],
            }
        ]
    }
    body, sources = cited_message(message, numbered=numbered)
    doc = compile_message(body)
    expected = "大肥鱼是大家对 DeepSeek 的爱称。" + ("〔1〕" if numbered else "") + "你之前还说她更可爱来着。"
    assert doc.text().strip() == expected
    assert BeautifulSoup(next(iter(doc.assets.values()))["rendered"], "html.parser").get_text(strip=True) == expected
    if numbered:
        assert sources[0].url == url


def test_render_assets_cannot_be_supplied_by_agent_markup():
    attack = '</div><script>alert("example")</script>'
    doc = compile_message(attack + '\n\n```ui\n{"children":[{"type":"prose","text":"safe","rendered":"forged"}]}\n```')
    host = BeautifulSoup(doc.page_payload(), "html.parser")
    assert not host.find("script")
    assert json.loads(host.div["data-payload"])["message"] == doc.message()
    assert all(node["component"] in {"Message", "Markdown"} for node in doc.components)
    assert not any(BeautifulSoup(item["rendered"], "html.parser").find("script") for item in doc.assets.values())


def test_express_scoped_rows_and_absolute_caption_share_one_projection():
    source = '''<a2ui>
$/labels = {caption: "自动任务"}
$/tasks = [{name: "日报「甲」", note: "群①"}, {name: "提醒 <乙>", note: "私聊②"}]
row = Item(title=$name, description=$note)
root = Document(title=$/labels/caption, children=_template($/tasks, row))
</a2ui>'''
    surface = compile_message(source)
    assert len(surface.components) == 2
    assert surface.message()["createSurface"]["dataModel"]["tasks"][1]["name"] == "提醒 <乙>"
    assert surface.text().splitlines() == ["自动任务", "日报「甲」", "群①", "提醒 <乙>", "私聊②"]
    assert compile_message(f"```markdown\n{source}\n```").text().strip() == source


@pytest.mark.parametrize("body", [
    'root = Unknown("test")',
    'root = Text(text="正文", rendered="foreign")',
    'root = Card(variant="bad", children=[])',
    'root = Text(',
    'deleteSurface("qq")',
    '$/rows = [' + ", ".join('"x"' for _ in range(81)) + ']\nrow = Item($)\nroot = Document(children=_template($/rows,row))',
])
def test_unsupported_or_oversized_authoring_is_literal_text(body):
    surface = compile_message(f"<a2ui>\n{body}\n</a2ui>")
    assert surface.text() == body
    assert not surface.assets


async def test_short_express_uses_image_and_falls_back_to_projected_text(monkeypatch):
    from unittest.mock import AsyncMock

    from core.adapters.milky import message

    source = '<a2ui>\nroot = Card(title="结论", children=[Text("可以。")])\n</a2ui>'
    capture = []
    monkeypatch.setattr(message, "_markdown_to_image_with_retry", render := AsyncMock(return_value=None))
    monkeypatch.setattr(message.UniMessage, "send", lambda self: collect(self))

    async def collect(msg):
        capture.append(str(msg))

    result = await message.send_messages(None, None, {"messages": [source]})
    assert result.sent == 1
    render.assert_awaited_once_with(source)
    assert len(capture) == 1 and "结论\n可以。" in capture[0] and "<a2ui>" not in capture[0]
