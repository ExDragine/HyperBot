"""The static QQ authoring profile shared by the compiler and the generated skill."""

import json
from functools import cache

from a2ui.core import STRICT_VALIDATION, Catalog, DataModel, MessageProcessor, MessageProcessorOptions
from a2ui.inference_formats import to_message_dicts
from a2ui.inference_formats.express import ExpressCompiler

from core.infrastructure.rendering.markdown_rich import MAX_RICH_BLOCK_CHARS, MAX_UI_COMPONENTS, MAX_UI_DEPTH
from core.infrastructure.rendering.message_catalog import CATALOG_ID, build_catalog

AUTHOR_COMPONENTS = ("Document", "Card", "Section", "Grid", "Column", "Row", "Heading", "Text", "Item")
EXPRESS_OPEN = "<a2ui>"
WIRE_OPEN = "```a2ui-json"


def authored_body(source: str) -> tuple[str, str] | None:
    source = source.strip()
    opening, _, rest = source.partition("\n")
    body, _, closing = rest.rpartition("\n")
    if (opening.strip(), closing.strip()) in {(EXPRESS_OPEN, "</a2ui>"), (WIRE_OPEN, "```")}:
        return opening.strip(), body
    return None


@cache
def author_catalog() -> Catalog:
    raw = build_catalog()
    raw["components"] = {k: raw["components"][k] for k in AUTHOR_COMPONENTS}
    raw["$defs"]["anyComponent"]["oneOf"] = [{"$ref": f"#/components/{k}"} for k in AUTHOR_COMPONENTS]
    return Catalog.from_json(raw, protocol_version="1.0")


def compile_authored(kind: str, body: str, surface_id: str) -> tuple[list[dict], dict, str]:
    if len(body) > MAX_RICH_BLOCK_CHARS:
        raise ValueError("Surface exceeds reply size limit")
    catalog = author_catalog()
    if kind == EXPRESS_OPEN:
        messages = to_message_dicts(ExpressCompiler([catalog]).compile(body, surface_id=surface_id))
        if len(messages) != 1:
            raise ValueError("Expected one static surface")
        message = messages[0]
    else:
        message = json.loads(body)
    surface = message["createSurface"]
    if (
        set(message) != {"version", "createSurface"}
        or message["version"] != "1.0"
        or surface["catalogId"] != CATALOG_ID
        or set(surface) - {"surfaceId", "catalogId", "components", "dataModel"}
    ):
        raise ValueError("Expected a QQ v1 createSurface message")
    surface["surfaceId"] = surface_id
    components = surface["components"]
    if not 0 < len(components) <= MAX_UI_COMPONENTS:
        raise ValueError("Surface exceeds component limit")
    for node in components:
        api = catalog.get_component(node["component"])
        if api is None or set(node) - {"id", *api.schema["properties"]}:
            raise ValueError("Unknown QQ component or property")
        for key, value in node.items():
            if isinstance(value, dict) and key != "children" and set(value) != {"@path"}:
                raise ValueError("Only path bindings are supported")
    processor = MessageProcessor([catalog], options=MessageProcessorOptions(validation_config=STRICT_VALIDATION))
    processor.process_messages(message)
    model = surface.get("dataModel", {})
    text = _bound_text(components, DataModel(model))
    return components, model, text


def _bound_text(components: list[dict], model: DataModel) -> str:
    nodes = {node["id"]: node for node in components}
    count = 0
    length = 0
    lines = []

    def append(value, scope):
        nonlocal length
        if isinstance(value, dict):
            value = model.get(DataModel.resolve_path(value["@path"], scope))
        if value is None or value == "":
            return
        if not isinstance(value, str):
            raise ValueError("A QQ text binding must resolve to text")
        length += len(value) + 1
        if length > MAX_RICH_BLOCK_CHARS:
            raise ValueError("Expanded text exceeds reply limit")
        lines.append(value)

    def visit(key: str, scope: str, depth: int):
        nonlocal count
        count += 1
        if count > MAX_UI_COMPONENTS or depth > MAX_UI_DEPTH:
            raise ValueError("Expanded surface exceeds layout limits")
        node = nodes[key]
        for prop in ("eyebrow", "title", "meta", "description", "text"):
            append(node.get(prop), scope)
        for child, child_scope in _scoped_children(node.get("children", []), model, scope):
            visit(child, child_scope, depth + 1)
        append(node.get("footer"), scope)

    visit("root", "/", 0)
    return "\n".join(lines)


def _scoped_children(children, model: DataModel, scope: str):
    if isinstance(children, list):
        for child in children:
            yield child, scope
        return
    path = DataModel.resolve_path(children["path"], scope)
    rows = model.get(path)
    if rows is not None and not isinstance(rows, list):
        raise ValueError("QQ template children require an array")
    for index in range(len(rows or [])):
        yield children["componentId"], f"{path.rstrip('/')}/{index}"
