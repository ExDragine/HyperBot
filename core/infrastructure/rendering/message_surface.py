"""Compile a complete QQ reply to a static A2UI v1 surface for both delivery formats."""

from __future__ import annotations

import html
import json
import secrets
from dataclasses import dataclass, field

from bs4 import BeautifulSoup
from markdown_it.tree import SyntaxTreeNode

from core.infrastructure.rendering.markdown_components import markdown_components_plugin
from core.infrastructure.rendering.markdown_math import message_markdown
from core.infrastructure.rendering.markdown_rich import UIBlock, parse_rich_block
from core.infrastructure.rendering.message_authoring import authored_body, compile_authored
from core.infrastructure.rendering.message_catalog import CATALOG_ID

RICH_FENCES = {"ui", "three", "flow", "chart", "stats", "timeline"}
CONTAINERS = {"blockquote", "bullet_list", "ordered_list", "list_item"}


@dataclass
class MessageSurface:
    components: list[dict] = field(default_factory=list)
    # Local render inputs, created by our Markdown parser and media loader only.
    assets: dict[str, dict] = field(default_factory=dict)
    surface_id: str = field(default_factory=lambda: secrets.token_hex(16))

    data_model: dict = field(default_factory=dict)
    authored_text: str | None = None

    def add(self, name: str, props: dict, *, root: bool = False) -> str:
        key = "root" if root else f"n{len(self.components)}"
        self.components.append({"id": key, "component": name, **props})
        return key

    def message(self) -> dict:
        return {
            "version": "1.0",
            "createSurface": {
                "surfaceId": self.surface_id,
                "catalogId": CATALOG_ID,
                "components": self.components,
                **({"dataModel": self.data_model} if self.data_model else {}),
            },
        }

    def page_payload(self) -> str:
        # An inert attribute, independent of the template, cannot terminate a script tag.
        payload = json.dumps(
            {"message": self.message(), "assets": self.assets}, ensure_ascii=False, separators=(",", ":")
        )
        return f'<div id="message-surface" data-payload="{html.escape(payload, quote=True)}"></div>'

    def text(self) -> str:
        if self.authored_text is not None:
            return self.authored_text
        nodes = {node["id"]: node for node in self.components}

        def visit(key: str) -> str:
            node = nodes[key]
            name = node["component"]
            if name in {"Markdown", "Prose"}:
                fragment = BeautifulSoup(self.assets[key]["rendered"], "html.parser")
                for link in fragment.find_all("a", href=True):
                    label, url = link.get_text(), str(link["href"])
                    link.replace_with(label if label == url else f"{label}（{url}）")
                return fragment.get_text()
            if name == "Item":
                return "\n".join(filter(None, (node.get("title"), node.get("meta"), node.get("description"))))
            header = [node.get(k) for k in ("eyebrow", "title", "description")]
            body = [visit(child) for child in node.get("children", [])]
            return "\n".join(
                str(value)
                for value in [*header, *_text_values(node), *body, node.get("footer")]
                if value is not None and value != ""
            )

        return visit("root")


def _text_values(node: dict) -> list:
    name = node["component"]
    if name == "Table":
        return [node.get("caption"), *(" | ".join(row) for row in [node["columns"], *node["rows"]])]
    if name == "Chart":
        config = node["config"]
        return [
            config.get("title"),
            config.get("unit"),
            ", ".join(config.get("labels", [])),
            *(f"{s['name']} · {', '.join(map(str, s['values']))}" for s in config.get("series", [])),
            *(f"{s['name']} · {s['value']}" for s in config.get("data", [])),
        ]
    if name in {"Timeline", "Stats", "List", "Facts", "Sources"}:
        config = node.get("config", node)
        fields = ("time", "label", "title", "value", "unit", "description", "detail", "content", "meta", "url")
        return [
            config.get("title") if config is not node else None,
            *(" · ".join(str(item[k]) for k in fields if item.get(k) is not None) for item in config["items"]),
        ]
    if name == "Map":
        return [node.get("caption"), f"{node['latitude']}, {node['longitude']}"]
    if name == "Flow":
        return [item["label"] for item in node["nodes"]]
    if name == "Three":
        return ["三维场景"]
    return [node.get(k) for k in ("text", "label", "value", "detail", "meta", "attribution", "alt", "caption", "url")]


class _MessageCompiler:
    def __init__(self, source: str):
        self.surface = MessageSurface()
        self.parser = message_markdown().use(markdown_components_plugin)
        self.prose_parser = message_markdown().disable("image")
        self.env = {}
        self.lines = source.splitlines(keepends=True)
        self.tree = SyntaxTreeNode(self.parser.parse(source, self.env))

    def rich_node(self, node: dict) -> str:
        props = dict(node)
        kind = props.pop("type")
        if "children" in props:
            props["children"] = [self.rich_node(child) for child in props["children"]]
        if kind == "steps":
            props["children"] = [self.step(item) for item in props.pop("items")]
        key = self.surface.add(kind.capitalize(), props)
        if kind == "prose":
            self.surface.assets[key] = {"rendered": self.prose_parser.render(props["text"])}
        return key

    def step(self, item: dict | str) -> str:
        if isinstance(item, str):
            item = {"title": item}
        return self.rich_node({"type": "item", **item})

    def document(self, config: dict) -> str:
        children = [self.rich_node(child) for child in config["children"]]
        return self.surface.add("Document", {**config, "children": children})

    def fence(self, node: SyntaxTreeNode) -> str | None:
        language = node.info.strip().split(maxsplit=1)
        kind = language[0].lower() if language else ""
        if kind == "mermaid":
            return self.surface.add("Mermaid", {"text": node.content})
        if kind not in RICH_FENCES:
            return None
        try:
            config = parse_rich_block(kind, node.content.strip()).model_dump(mode="json", exclude_none=True)
        except ValueError, TypeError:
            return None  # Invalid blocks retain the original, escaped code.
        if kind == "ui":
            return self.document(config)
        if kind in {"three", "flow"}:
            return self.document({"children": [config]})
        child = self.rich_node({"type": kind, "config": config})
        return self.surface.add("DataPanel", {"children": [child]})

    def block(self, node: SyntaxTreeNode) -> str:
        if node.type == "hyperbot_component" and (data := node.meta.get("node")):
            config = UIBlock.model_validate({"children": [data]}).model_dump(mode="json", exclude_none=True)
            return self.document(config)
        if node.type == "fence" and (key := self.fence(node)):
            return key
        if node.type in CONTAINERS:
            props = {"tag": node.tag, "children": [self.block(child) for child in node.children]}
            if (start := node.attrGet("start")) is not None:
                props["start"] = int(start)
            return self.surface.add("MarkdownGroup", props)
        rendered = self.parser.renderer.render(node.to_tokens(), self.parser.options, self.env)
        start, end = node.map or (0, 0)
        source = "".join(self.lines[start:end])
        # Container delimiters belong to MarkdownGroup, not to its paragraph.
        if node.type == "paragraph" and len(node.children) == 1:
            source = node.children[0].content
        key = self.surface.add("Markdown", {"text": source})
        self.surface.assets[key] = {"rendered": rendered}
        return key


def compile_message(source: str) -> MessageSurface:
    if authored := authored_body(source):
        surface = MessageSurface()
        try:
            surface.components, surface.data_model, surface.authored_text = compile_authored(*authored, surface.surface_id)
        except (ValueError, TypeError, KeyError, IndexError, AttributeError, SyntaxError, RecursionError):
            # Invalid authoring stays copyable, with no Markdown/HTML interpretation.
            surface.add("Text", {"text": authored[1]}, root=True)
        return surface
    compiler = _MessageCompiler(source)
    children = [compiler.block(child) for child in compiler.tree.children]
    compiler.surface.add("Message", {"children": children}, root=True)
    return compiler.surface
