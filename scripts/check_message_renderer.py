"""Smoke-test the production Markdown renderer with a real Chromium browser.

Browser plugin not available in CI; use the project's locked Playwright runtime.
Flow: composed Markdown -> trusted UI -> long PNG -> rerender at narrow width.
"""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import os
import secrets
import sys
import tempfile
from pathlib import Path

from PIL import Image

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from utils import browser_runtime, markdown_media, markdown_render  # noqa: E402
from utils.command_cards import CardRow, card_page  # noqa: E402
from utils.task_list_reply import task_list_source  # noqa: E402

ui = {
    "title": "HyperBot QQ · 方案比较与任务说明",
    "children": [
        {
            "type": "callout",
            "title": "先看结论",
            "text": "根据任务选择展示方式。核心结论清楚，点开长图后可以阅读完整细节。",
            "status": "success",
        },
        {
            "type": "grid",
            "columns": 2,
            "children": [
                {
                    "type": "card",
                    "title": "本地部署",
                    "children": [
                        {"type": "badge", "text": "可离线", "status": "success"},
                        {"type": "text", "text": "适合需要本地处理数据的任务。需要维护硬件、模型和服务。"},
                        {"type": "link", "label": "示例文档", "url": "https://example.com/local"},
                    ],
                },
                {
                    "type": "card",
                    "title": "托管 API",
                    "children": [
                        {"type": "badge", "text": "依赖网络", "status": "warning"},
                        {"type": "text", "text": "无需维护推理服务。先核对费用、数据要求和接口能力。"},
                        {
                            "type": "code",
                            "text": 'const result = await client.responses.create({\n  model: "your-model",\n  input: "Hello"\n});',
                        },
                    ],
                },
            ],
        },
        {"type": "heading", "text": "同一数据，组合展示"},
        {
            "type": "column",
            "children": [
                {
                    "type": "stats",
                    "config": {
                        "columns": 3,
                        "items": [
                            {"label": "示例指标 A", "value": "12", "unit": "项"},
                            {"label": "示例指标 B", "value": "8", "unit": "项"},
                            {"label": "示例指标 C", "value": "4", "unit": "项"},
                        ],
                    },
                },
                {
                    "type": "chart",
                    "config": {
                        "type": "bar",
                        "title": "示例数据，不代表实际评测",
                        "labels": ["方案 A", "方案 B", "方案 C"],
                        "series": [{"name": "示例值", "values": [12, 8, 4]}],
                    },
                },
            ],
        },
        {
            "type": "table",
            "columns": ["比较维度", "本地部署", "托管 API"],
            "rows": [["维护", "自行维护", "服务方维护"], ["网络", "可离线", "需要网络"]],
        },
        {"type": "steps", "items": ["确认需求和约束", "用实际任务验证效果", "再决定部署方式"]},
        {
            "type": "mermaid",
            "text": "flowchart LR\nA[用户问题] --> B[选择内容模块]\nB --> C[渲染长图]\nC --> D[发送 QQ]",
        },
        {
            "type": "timeline",
            "config": {
                "title": "示例执行过程",
                "items": [
                    {"time": "第一步", "title": "准备", "content": "确认输入数据", "status": "success"},
                    {"time": "第二步", "title": "验证", "content": "核对结果与来源"},
                ],
            },
        },
        {
            "type": "row",
            "children": [
                {
                    "type": "card",
                    "title": "完整细节",
                    "children": [{"type": "text", "text": "长图保留必要说明。用户可以点开并放大查看。\n" * 8}],
                },
                {
                    "type": "card",
                    "title": "文本转义验证",
                    "children": [
                        {
                            "type": "text",
                            "text": "<script>window.injection = true</script>\n<img src=x onerror=alert(1)> 应作为普通文字出现。",
                        }
                    ],
                },
            ],
        },
    ],
}


def load_cases():
    cases = {"compat": ui}
    for name in ("article", "comparison", "guide", "media"):
        cases[name] = json.loads(
            (PROJECT_ROOT / "skills" / "rich-markdown" / "examples" / f"{name}.json").read_text(encoding="utf-8")
        )
        source = (PROJECT_ROOT / "skills" / "rich-markdown" / "examples" / f"{name}.md").read_text(encoding="utf-8")
        cases[f"markdown-{name}"] = {"title": source.splitlines()[0].removeprefix("# "), "markdown": source}
    cases["compat"]["children"].append(
        {
            "type": "prose",
            "text": "**粗体与公式** $E=mc^2$ <script>window.injection = true</script> "
            "[危险链接](javascript:alert(1)) ![不加载图片](https://example.com/image.png)",
        }
    )
    skill = (PROJECT_ROOT / "skills/qq-a2ui/SKILL.md").read_text(encoding="utf-8")
    example = skill.split("\n<a2ui>\n", 1)[1].split("\n</a2ui>", 1)[0]
    cases["express"] = {"title": "方案比较", "markdown": f"<a2ui>\n{example}\n</a2ui>"}
    rows = [
        {"name": "日报「甲」", "status": "启用", "detail": "job-1 → group:100"},
        {"name": "提醒 <乙>", "status": "暂停", "detail": "job-2 → user:200"},
    ]
    cases["bound-tasks"] = {"title": "自动任务（2 项）", "markdown": task_list_source(rows, "")}
    for name, title, records in (
        ("command-model", "当前模型配置", [CardRow("对话模型", "gpt-model"), CardRow("辅助模型", "本地模型")]),
        ("command-task", "任务详情", [
            CardRow("日报 <甲>", "ID：job_17\n目标：group:42", "暂停"),
            CardRow("Prompt", "保留 **原文** 和换行：\n<按钮>"),
        ]),
    ):
        page = card_page(title, records)
        cases[name] = {
            "title": title, "surface": page,
            "rows": [[v for v in (row.title, row.meta, row.description) if v] for row in records],
        }
    return cases


def command_card_checks(case, observed):
    if "surface" in case:
        expected_text = "\n".join([case["title"], *(field for row in case["rows"] for field in row)])
        return {
            "command_card": observed["cards"] == 1 and observed["taskRows"] == case["rows"],
            "command_plain_text": case["surface"].text() == expected_text,
        }
    return {}


def case_checks(name, observed, width, image):
    checks = {}
    if name == "express":
        checks["express_cards"] = observed["cards"] == 2 and observed["textNodes"] == ["适合离线使用", "适合多人协作"]
        checks["responsive_grid"] = len(observed["gridColumns"].split()) == (2 if width == 1000 else 1)
    if name == "bound-tasks":
        checks["task_title_fits"] = observed["singleLineTitle"]
        checks["scoped_rows"] = observed["taskRows"] == [
            ["日报「甲」", "启用", "job-1 → group:100"], ["提醒 <乙>", "暂停", "job-2 → user:200"]
        ]
    if name == "compat":
        checks.update(observed["technical_layout"])
        checks.update(
            {
                "long_image": image.height > 1500,
                "chart": observed["chart"] == "true"
                and observed["chartWidth"] > 100
                and observed["chartHeight"] > 100
                and observed["chartPaths"] >= 3,
                "mermaid": observed["mermaid"] == "true",
                "prose": observed["bold"] and observed["math"] and observed["images"] == 0,
                "escaped_text": "window.injection = true" in observed["text"],
                "responsive_grid": len(observed["gridColumns"].split()) == (2 if width == 1000 else 1),
                "multiple_a2ui_documents": observed["secondReady"] and observed["secondMath"],
                "ordinary_markdown_styles": observed["markdownListStyle"] == "disc",
                "highlighted_code": observed["highlightedCode"],
                "shadcn_primitives": observed["cardSlots"] > 0 and observed["componentSlots"] >= 6,
            }
        )
    elif name == "article":
        checks.update(
            {
                "article_composition": observed["sections"] == 2 and observed["cards"] == 0,
                "article_content": observed["bold"] and observed["list"] and observed["facts"] and observed["sources"],
            }
        )
    elif name == "comparison":
        checks.update(
            {
                "comparison_composition": observed["cards"] == 3
                and observed["weightedTable"] == 3
                and observed["footer"]
                and observed["labelSize"] >= 22
                and observed["tableSize"] >= (25 if width == 1000 else 23),
                "responsive_grid": len(observed["gridColumns"].split()) == (2 if width == 1000 else 1),
            }
        )
    elif name == "guide":
        checks.update(
            {"guide_composition": observed["progress"] == "50" and observed["quote"] and observed["sources"]}
        )
    if name == "media":
        checks.update(
            {
                "media_images": len(observed["mediaImages"]) == 1 and all(observed["mediaImages"]),
                "map_overlay": len(observed["mapLayers"]) == 1 and all(observed["mapLayers"]),
                "isolated_frame": observed["frame"] and observed["frameImage"] and 0.15 < observed["frameRatio"] <= 4,
                "card_colors": len(set(observed["colored"])) == 2,
                "failure_fallback": observed["fallback"],
                "badges_fit": len(observed["badgeWidths"]) == 4 and max(observed["badgeWidths"]) < 100,
                "trailing_spacing": observed["trailingGap"] >= 25,
            }
        )
    if name == "live":
        checks.update(
            {
                "public_images_and_map": len(observed["mediaImages"]) == 1
                and all(observed["mediaImages"])
                and len(observed["mapLayers"]) == 1
                and all(observed["mapLayers"]),
                "public_frame": observed["frame"] and observed["frameImage"],
                "no_media_fallback": not observed["fallback"],
            }
        )
    if name.startswith("markdown-"):
        checks.update(markdown_case_checks(name, observed, width))
    return checks


def markdown_case_checks(name, observed, width):
    checks = {"no_component_markers": "::card" not in observed["text"] and "::steps" not in observed["text"]}
    if name == "markdown-article":
        checks["markdown_sections"] = observed["allSections"] == 2 and observed["allCards"] == 1
    elif name == "markdown-comparison":
        checks["colored_comparison"] = observed["allCards"] == 2 and len(set(observed["allColors"])) == 2
        checks["responsive_grid"] = len(observed["gridColumns"].split()) == (2 if width == 1000 else 1)
        checks["native_markdown_table"] = observed["allTables"] == 1
    elif name == "markdown-guide":
        checks["markdown_step_commands"] = observed["stepCount"] == 3 and observed["stepCode"] == 2
        checks["markdown_step_formatting"] = observed["stepBold"] == 3
    elif name == "markdown-media":
        checks["standalone_media"] = len(observed["allMediaImages"]) == 1 and all(observed["allMediaImages"])
        checks["standalone_map"] = len(observed["allMapLayers"]) == 1 and all(observed["allMapLayers"])
        checks["isolated_frame"] = observed["frameImage"] and observed["allFrames"] == 1
        checks["local_media_failure"] = observed["allFallbacks"] == 1
    return checks


async def fixture_address(url):
    return "8.8.8.8", "example.com"


async def fixture_get(self, url, **kwargs):
    """Deterministic public-source fixtures; production capture/render functions stay real."""
    if url.endswith("unavailable.png"):
        raise ValueError("Expected fixture failure")
    if "tile.openstreetmap.org" in url:
        buffer = io.BytesIO()
        Image.new("RGB", (256, 256), "#dbeafe").save(buffer, format="PNG")
        return buffer.getvalue(), "image/png"
    if url.endswith("demo.png"):
        buffer = io.BytesIO()
        picture = Image.new("RGB", (900, 480), "#dbeafe")
        from PIL import ImageDraw

        draw = ImageDraw.Draw(picture)
        draw.rounded_rectangle((70, 60, 450, 410), radius=35, fill="#60a5fa")
        draw.ellipse((510, 90, 800, 380), fill="#a78bfa")
        draw.line((0, 440, 900, 440), fill="#1d4ed8", width=4)
        picture.save(buffer, format="PNG")
        return buffer.getvalue(), "image/png"
    if "openstreetmap.org" in url:
        body = '<h1>地图加载测试 · 非真实底图</h1><img class="leaflet-tile" src="https://example.com/media/demo.png" style="width:85%;height:240px;object-fit:cover"><p>31.2304, 121.4737 · 测试标记</p>'
    else:
        body = '<h1>独立页面 · 公开仪表盘测试</h1><p>此模块在隔离浏览器中加载，然后以离线快照嵌入。</p><div style="display:flex;gap:24px"><section style="background:#ecfdf5"><h2>资料</h2><p>静态图像</p></section><section style="background:#f5f3ff"><h2>网页</h2><p>独立模块</p></section></div>'
    page = (
        '<!doctype html><meta charset="utf-8"><style>body{margin:20px;font:24px sans-serif;color:#18181b}section{padding:20px;border-radius:16px;min-width:0;flex:1}h1{font-size:26px;margin:0 0 16px}h2{font-size:24px}p{font-size:20px;margin:14px 0}</style>'
        + body
    )
    return page.encode(), "text/html; charset=utf-8"


def configure_fake_dns(enabled, original_address):
    if enabled:

        async def fake_address(url):
            _, host = await original_address(url)
            raise markdown_media.FakeIPAddress(host)

        markdown_media.public_address = fake_address


def composed_source(name, case):
    if "markdown" in case:
        return case["markdown"]
    source = "```ui\n" + json.dumps(case, ensure_ascii=False) + "\n```\n"
    if name == "compat":
        second = {
            "title": "第二段独立消息",
            "children": [
                {"type": "prose", "text": "**独立挂载与公式** $a^2+b^2=c^2$"},
                {"type": "progress", "label": "准备完成", "value": 100},
                {"type": "separator", "label": "继续阅读"},
            ],
        }
        source += "\n普通 Markdown 列表仍保留标记：\n\n- 第一项\n- 第二项\n\n"
        long_url = "https://example.com/" + "a" * 160
        source += f'```python\ndef endpoint():\n    return "{long_url}"\n```\n\n'
        source += "```ui\n" + json.dumps(second, ensure_ascii=False) + "\n```\n"
        long_sum = " + ".join(f"(x_{{{i}}} + 1)" for i in range(40))
        source += f"\n$$S = {long_sum}$$\n\n$$x=1$$\n\n"
        source += r"$$\text{" + "W" * 160 + "}$$\n\n"
        source += (
            '::section{table_layout="records"}\n'
            "| 名称 | **概率** | 分段 | 用时 | 贡献 |\n|---|---|---|---|---|\n| 命中 | 80% | 5 | 5 | 4 |\n::\n\n"
        )
        for distance in (90, 1600):
            flow = {
                "type": "flow",
                "nodes": [{"id": "a", "label": "检查"}, {"id": "b", "label": "返回", "y": distance}],
                "edges": [{"source": "a", "target": "b", "label": "命中"}],
            }
            source += "```flow\n" + json.dumps(flow, ensure_ascii=False) + "\n```\n\n"
        source += r"""
| 测试 | 实际公式 |
| --- | --- |
| 矩阵 | $A=\begin{pmatrix}1 & 2 \\ 3 & 4\end{pmatrix}$ |

::card{title="误差项"}
若黎曼猜想成立，则 \(\pi(x)=\operatorname{Li}(x)+O\!\left(\sqrt{x}\log x\right)\)。
::
"""
    if name == "media":
        source += "\n外部模块之后的普通正文也需要保持间距。\n"
    return source


async def render_case(name, case, width):
    if "surface" in case:
        return await markdown_render.surface_to_image(case["surface"], width=width)
    return await markdown_render.markdown_to_image(composed_source(name, case), width=width)


async def verify(
    output_dir: Path, *, live_media: bool = False, fake_ip_dns: bool = False, iframe_url: str = "https://example.com/"
) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    original_wait = markdown_render._wait_for_renderer_ready
    original_logging = markdown_render._attach_page_logging
    original_fetch = markdown_media.PublicFetcher.get
    original_address = markdown_media.public_address
    if live_media:
        cases = {
            "live": {
                "title": "公开媒体加载验证",
                "children": [
                    load_cases()["media"]["children"][0],
                    {
                        "type": "image",
                        "url": "https://www.python.org/static/community_logos/python-logo.png",
                        "alt": "Python 官网标志",
                        "caption": "公开图片加载测试",
                    },
                    {
                        "type": "map",
                        "title": "真实 OpenStreetMap 底图",
                        "latitude": 31.2304,
                        "longitude": 121.4737,
                        "zoom": 13,
                        "height": 420,
                        "caption": "网络展示测试，坐标为示例地点",
                    },
                    {"type": "iframe", "title": "公开网页快照", "url": iframe_url, "height": 420},
                ],
            }
        }
        widths = (1000,)
    else:
        cases = load_cases()
        widths = (1000, 390)
        markdown_media.PublicFetcher.get = fixture_get
        markdown_media.public_address = fixture_address
    configure_fake_dns(fake_ip_dns, original_address)
    try:
        for name, case in cases.items():
            for width in widths:
                observed = {}
                page_errors = []
                remote_requests = []

                async def after_load(page, observed=observed, name=name):
                    await original_wait(page)
                    observed.update(
                        await page.evaluate("""() => {
                        const doc = document.querySelector('.md-ui-document');
                        const content = document.querySelector('#markdown-content');
                        const mapLayers = root => [...root.querySelectorAll('.md-leaflet-map')].map(map => {
                            const images = [...map.querySelectorAll('img.leaflet-image-layer')];
                            return map.dataset.mapRendered === 'true' && images.length === 1
                                && images.every(image => image.complete && image.naturalWidth > 100);
                        });
                        const following = doc.parentElement.nextElementSibling?.querySelector('.md-markdown-fragment > *, .md-ui-document');
                        const modules = [...doc.children].map(node => (getComputedStyle(node).display === "contents" ? node.firstElementChild : node).getBoundingClientRect());
                        const heading = doc.querySelector('.md-ui-title');
                        const table = doc.querySelector('.md-ui-table');
                        const chart = doc.querySelector('.md-chart-canvas svg');
                        const prose = doc.querySelector('.md-ui-prose');
                        const grid = doc.querySelector('.md-ui-grid');
                        const label = doc.querySelector('.md-stat-label');
                        const progress = doc.querySelector('[role=progressbar]');
                        const second = document.querySelectorAll('.md-ui-document')[1];
                        const alertTitle = doc.querySelector('[data-slot="alert-title"]');
                        const alertIcon = alertTitle?.closest('.md-ui-alert')?.querySelector('svg');
                        return {
                            title: document.title,
                            textNodes: [...doc.querySelectorAll('.md-ui-text')].map(n => n.innerText),
                            singleLineTitle: heading && heading.clientHeight <= parseFloat(getComputedStyle(heading).lineHeight) + 1,
                            taskRows: [...doc.querySelectorAll('.md-ui-item-content')].map(row =>
                                [...row.querySelectorAll('.md-ui-item-title, .md-ui-item-meta, .md-ui-description')].map(n => n.innerText)),

                            allSections: content.querySelectorAll('.md-ui-section').length,
                            allCards: content.querySelectorAll('.md-ui-card').length,
                            allColors: [...content.querySelectorAll('.md-ui-card')].map(c => getComputedStyle(c).backgroundColor),
                            allTables: content.querySelectorAll('table').length,
                            stepCount: content.querySelectorAll('.md-ui-steps > li').length,
                            stepCode: content.querySelectorAll('.md-ui-steps pre code').length,
                            stepBold: content.querySelectorAll('.md-ui-steps strong').length,
                            highlightedCode: !!content.querySelector('.md-markdown-fragment > pre > code.language-python .token'),
                            codeBlocksFit: [...content.querySelectorAll('pre')].every(p => p.scrollWidth <= p.clientWidth),
                            allMediaImages: [...content.querySelectorAll('.md-ui-picture')].map(i => i.complete && i.naturalWidth > 100),
                            allMapLayers: mapLayers(content),
                            allFrames: content.querySelectorAll('iframe[sandbox=""]').length,
                            allFallbacks: content.querySelectorAll('.md-media-fallback').length,
                            state: window.__HYPERBOT_RENDER__,
                            messageEngine: doc.dataset.messageEngine,
                            cardSlots: doc.querySelectorAll('[data-slot="card"]').length,
                            componentSlots: doc.querySelectorAll('[data-slot]').length,
                            alertAligned: !alertTitle || !!alertIcon && Math.abs(alertTitle.getBoundingClientRect().top - alertIcon.getBoundingClientRect().top) < 10,
                            secondReady: second?.dataset.messageEngine === 'a2ui',
                            secondMath: !!second?.querySelector('.katex'),
                            markdownListStyle: document.querySelector('#message-surface a2ui-react-markdowngroup > ul') ? getComputedStyle(document.querySelector('#message-surface a2ui-react-markdowngroup > ul')).listStyleType : null,
                            text: document.body.textContent,
                            width: document.querySelector('#markdown-content').clientWidth,
                            scrollWidth: document.querySelector('#markdown-content').scrollWidth,
                            chart: doc.querySelector('[data-chart-rendered]')?.dataset.chartRendered,
                            chartWidth: chart?.getBoundingClientRect().width,
                            chartHeight: chart?.getBoundingClientRect().height,
                            chartPaths: chart?.querySelectorAll('path').length,
                            mermaid: doc.querySelector('[data-mermaid-rendered]')?.dataset.mermaidRendered,
                            gridColumns: grid ? getComputedStyle(grid).gridTemplateColumns : null,
                            scripts: content.querySelectorAll('script').length,
                            images: prose?.querySelectorAll('img').length,
                            unsafeLinks: content.querySelectorAll('a[href^="javascript:"]').length,
                            math: !!prose?.querySelector('.katex'),
                            bold: !!prose?.querySelector('strong'),
                            gaps: modules.slice(1).map((rect, i) => rect.top - modules[i].bottom),
                            shortColumnRatio: table ? table.querySelector('th').getBoundingClientRect().width
                                / table.getBoundingClientRect().width : null,
                            labelSize: label ? parseFloat(getComputedStyle(label).fontSize) : null,
                            tableSize: table ? parseFloat(getComputedStyle(table).fontSize) : null,
                            sections: doc.querySelectorAll('.md-ui-section').length,
                            cards: doc.querySelectorAll('.md-ui-card').length,
                            list: !!doc.querySelector('.md-list-divided'),
                            facts: !!doc.querySelector('dl'),
                            quote: !!doc.querySelector('.md-ui-quote'),
                            sources: !!doc.querySelector('.md-ui-sources'),
                            progress: progress?.getAttribute('aria-valuenow'),
                            weightedTable: doc.querySelectorAll('colgroup col').length,
                            footer: !!doc.querySelector('.md-ui-card-footer'),
                            mediaImages: [...doc.querySelectorAll('.md-ui-picture')].map(i => i.complete && i.naturalWidth > 100),
                            mapLayers: mapLayers(doc),
                            frame: !!doc.querySelector('iframe[sandbox=""]'),
                            frameRatio: doc.querySelector('iframe')?.getBoundingClientRect().height / doc.querySelector('iframe')?.getBoundingClientRect().width,
                            colored: [...doc.querySelectorAll('.md-ui-card')].map(c => getComputedStyle(c).backgroundColor),
                            badgeWidths: [...doc.querySelectorAll('.md-ui-row > a2ui-react-badge > .md-ui-badge')].map(b => b.getBoundingClientRect().width),
                            fallback: !!doc.querySelector('.md-media-fallback'),
                            trailingGap: following ? following.getBoundingClientRect().top - doc.getBoundingClientRect().bottom : null
                        };
                    }""")
                    )

                    observed["frameImage"] = False
                    if name == "compat":
                        observed["technical_layout"] = await page.evaluate(r"""() => {
                            const all = selector => [...document.querySelectorAll(selector)];
                            const [sum, short, atomic] = all('.md-markdown-fragment > p .katex-display');
                            const chunks = [...sum.querySelector('.katex-html').children];
                            const cells = all('.md-table-records tbody td');
                            const diagram = document.querySelector('.md-flow[data-flow-rendered=true]');
                            const branches = document.querySelector('.md-flow-branches');
                            const matrix = all('.md-markdown-fragment > table td mtable mtr').map(row =>
                                [...row.querySelectorAll('mtd')].map(cell => cell.textContent));
                            const errorTerm = all('.md-ui-prose .katex').find(el => el.querySelector('annotation').textContent.includes('Li}'));
                            const fontSize = selector => parseFloat(getComputedStyle(document.querySelector(selector)).fontSize);
                            const minBodySize = document.documentElement.clientWidth <= 600 ? 24 : 26;
                            return {
                                readable_type: fontSize('.markdown-body') >= minBodySize
                                    && fontSize('.md-markdown-fragment > pre > code.language-python') >= minBodySize
                                    && fontSize('.md-ui-prose .katex') >= minBodySize * 1.09,
                                matrix_rows: JSON.stringify(matrix) === '[["1","2"],["3","4"]]',
                                tex_spacing: !!errorTerm && !errorTerm.querySelector('.katex-html').textContent.includes('!')
                                    && errorTerm.querySelector('annotation').textContent.includes('O\\!'),
                                wrapped_sum: chunks.at(-1).offsetTop > chunks[0].offsetTop
                                    && sum.scrollWidth <= sum.clientWidth + 1
                                    && sum.querySelectorAll('.md-math-term').length === 40
                                    && sum.querySelector('annotation').textContent.endsWith('x_{39} + 1)'),
                                compact_math: !short.classList.contains('md-math-wrap'),
                                atomic_math: atomic.querySelector('code')?.textContent.includes('W'.repeat(160))
                                    && atomic.scrollWidth <= atomic.clientWidth + 1,
                                record_fields: cells.length === 5 && cells[1].querySelector('.md-record-label strong')?.textContent === '概率'
                                    && cells[1].textContent.endsWith('80%') && cells[4].textContent.endsWith('4'),
                                column_table: getComputedStyle(document.querySelector('.md-ui-table tbody tr')).display === 'table-row',
                                flow_layouts: !!diagram?.querySelector('.react-flow__edge') && branches?.querySelector('dd')?.textContent === '命中 → 返回',
                            };
                        }""")
                    frame_node = await page.query_selector("iframe.md-ui-frame")
                    if frame_node:
                        frame = await frame_node.content_frame()
                        observed["frameImage"] = await frame.evaluate(
                            "!!document.querySelector('img')?.complete && document.querySelector('img').naturalWidth > 100"
                        )

                def logging(page, page_errors=page_errors, remote_requests=remote_requests):
                    original_logging(page)
                    page.on("pageerror", lambda error: page_errors.append(str(error)))
                    page.on(
                        "request",
                        lambda request: (
                            remote_requests.append(request.url)
                            if request.url.startswith(("http:", "https:"))
                            else None
                        ),
                    )

                markdown_render._wait_for_renderer_ready = after_load
                markdown_render._attach_page_logging = logging
                png = await render_case(name, case, width)
                if not png:
                    raise RuntimeError("Renderer returned no image")
                image = Image.open(io.BytesIO(png))
                (output_dir / f"{name}-{width}.png").write_bytes(png)
                checks = {
                    "page_identity": observed["title"] == "Markdown Rendered",
                    "meaningful_content": case["title"] in observed["text"],
                    "ready": observed["state"]["state"] == "ready",
                    "react_components": observed["messageEngine"] == "a2ui"
                    and observed["cardSlots"] == observed["cards"],
                    "no_render_errors": not observed["state"]["errors"] and not page_errors,
                    "no_remote_requests": not remote_requests,
                    "no_horizontal_overflow": observed["scrollWidth"] <= observed["width"],
                    "complete_code_blocks": observed["codeBlocksFit"],
                    "alert_alignment": observed["alertAligned"],
                    "image_size": image.width == width and image.height > (100 if "surface" in case or name in {"express", "bound-tasks"} else 600),
                    "spacing": all(gap >= 25 for gap in observed["gaps"]),
                    "no_injected_content": observed["scripts"] == 0 and observed["unsafeLinks"] == 0,
                }
                checks.update(command_card_checks(case, observed))
                checks.update(case_checks(name, observed, width, image))
                result = {
                    "case": name,
                    "viewport": width,
                    "png_size": image.size,
                    "bytes": len(png),
                    "checks": checks,
                    "render_errors": observed["state"]["errors"],
                    "page_errors": page_errors,
                }
                (output_dir / f"{name}-{width}.json").write_text(json.dumps(result, ensure_ascii=False, indent=2))
                print(json.dumps(result, ensure_ascii=False))
                if not all(checks.values()):
                    raise RuntimeError(f"Renderer smoke check failed: {result}")
    finally:
        markdown_render._wait_for_renderer_ready = original_wait
        markdown_render._attach_page_logging = original_logging
        markdown_media.PublicFetcher.get = original_fetch
        markdown_media.public_address = original_address
        await browser_runtime.close_browser()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=Path(tempfile.mkdtemp(prefix="hyperbot-ui-")))
    parser.add_argument(
        "--live-media", action="store_true", help="Verify real public sources (requires public network access)"
    )
    parser.add_argument(
        "--fake-ip-dns", action="store_true", help="Exercise real DoH fallback with simulated Fake-IP DNS"
    )
    parser.add_argument("--iframe-url", default="https://example.com/", help="Public frame URL for --live-media")
    args = parser.parse_args()
    if args.fake_ip_dns and not args.live_media:
        parser.error("--fake-ip-dns requires --live-media")
    with tempfile.TemporaryDirectory(prefix="hyperbot-render-config-") as directory:
        config = Path(directory) / "env.toml"
        config.write_text(
            'config_version = 2\n[dashboard]\npassword = "renderer-qa"\njwt_secret = '
            + json.dumps(secrets.token_hex(32))
            + "\n",
            encoding="utf-8",
        )
        os.environ["HYPERBOT_CONFIG"] = str(config)
        os.environ["NICKNAME"] = '["Renderer QA"]'
        markdown_render.CACHE_DIR = Path(directory) / "cache"
        asyncio.run(
            verify(
                args.output_dir, live_media=args.live_media, fake_ip_dns=args.fake_ip_dns, iframe_url=args.iframe_url
            )
        )


if __name__ == "__main__":
    main()
