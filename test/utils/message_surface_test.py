# ruff: noqa: S101

import json

import pytest
from bs4 import BeautifulSoup

from utils.agents.citations import cited_message
from utils.message_catalog import build_catalog
from utils.message_surface import compile_message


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
