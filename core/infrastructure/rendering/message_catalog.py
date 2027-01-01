"""Derive the A2UI catalog from the same models that validate agent-authored blocks."""

from core.infrastructure.rendering.markdown_rich import UIBlock

CATALOG_ID = "https://raw.githubusercontent.com/ExDragine/HyperBot/master/renderer/src/catalogs/message-v1.json"
COMMON = "https://a2ui.org/specification/v1_0/common_types.json"


def _include_refs(value, definitions, leaves):
    if isinstance(value, list):
        for item in value:
            _include_refs(item, definitions, leaves)
    if isinstance(value, dict):
        ref = value.get("$ref", "").removeprefix("#/$defs/")
        if ref and ref in definitions and ref not in leaves:
            leaves[ref] = definitions[ref]
            _include_refs(leaves[ref], definitions, leaves)
        for item in value.values():
            _include_refs(item, definitions, leaves)


def build_catalog() -> dict:
    schema = UIBlock.model_json_schema()
    definitions = schema["$defs"]
    components = {}
    leaves = {}
    children = {"$ref": f"{COMMON}#/$defs/ChildList"}

    def define(name, properties, required):
        components[name] = {
            "type": "object",
            "properties": {"component": {"const": name}, **properties},
            "required": ["component", *required],
        }
        _include_refs(properties, definitions, leaves)

    for entry in schema["properties"]["children"]["items"]["oneOf"]:
        model = definitions[entry["$ref"].split("/")[-1]]
        properties = dict(model["properties"])
        kind = properties.pop("type")
        required = [key for key in model["required"] if key != "type"]
        if "children" in properties:
            properties["children"] = children
        if kind.get("const") == "steps":
            properties.pop("items")
            properties["children"] = children
            required = ["children"]
        for name in kind.get("enum") or [kind["const"]]:
            define(name.capitalize(), properties, required)

    # Markdown Mermaid fences are independent of the legacy UI text field limit.
    components["Mermaid"]["properties"]["text"] = {"type": "string"}
    define("Message", {"children": children}, ["children"])
    define("Document", {**schema["properties"], "children": children}, ["children"])
    define("DataPanel", {"children": children}, ["children"])
    define("Item", definitions["UIItem"]["properties"], ["title"])
    for name in ("Document", "Card", "Section", "Heading", "Text", "Item"):
        properties = components[name]["properties"]
        for key in ("title", "eyebrow", "description", "footer", "text", "meta"):
            if key in properties:
                properties[key] = {"$ref": f"{COMMON}#/$defs/DynamicString"}
    define("Markdown", {"text": {"type": "string"}}, ["text"])
    define(
        "MarkdownGroup",
        {"tag": {"enum": ["blockquote", "ul", "ol", "li"]}, "start": {"type": "integer"}, "children": children},
        ["tag", "children"],
    )
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": CATALOG_ID,
        "catalogId": CATALOG_ID,
        "protocolVersion": "1.0",
        "components": components,
        "functions": {},
        "$defs": {
            **leaves,
            "anyComponent": {"oneOf": [{"$ref": f"#/components/{n}"} for n in components]},
            "anyFunction": {"not": {}},
        },
    }
