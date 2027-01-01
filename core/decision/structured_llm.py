"""Select one SDK output contract and supply a schema only when it needs one."""

import json
import re

from pydantic import BaseModel
from pydantic_ai import NativeOutput, PromptedOutput, TextOutput, ToolOutput


def structured_output(schema: type[BaseModel], options: dict, *, allow_prose=False, optional_draft=False):
    """Return the output type and any extra instructions for text-only providers."""
    match options["method"]:
        case "json_schema":
            return NativeOutput(schema, strict=options.get("strict")), ""
        case "function_calling":
            return ToolOutput(schema), ""
        case "json_mode":
            return PromptedOutput(schema), ""
        case "text_json":
            pass
        case _:
            raise ValueError("Unknown structured output method")

    def validate(text: str):
        if allow_prose and len(text) <= 150_000:
            start, end = text.find("{"), text.rfind("}")
            if 0 <= start < end:
                text = text[start:end + 1]
        try:
            return parse_json_response(schema, text)
        except ValueError:
            if not optional_draft:
                raise
            # Research can return usable sources without a valid draft.
            return None

    instructions = "\nReturn only valid JSON matching this schema:\n" + json.dumps(
        schema.model_json_schema(), ensure_ascii=False,
    )
    return TextOutput(validate), instructions


def parse_json_response(schema: type[BaseModel], message):
    content = getattr(message, "content", message)
    if isinstance(content, list):
        content = "".join(
            part.get("text", "") if isinstance(part, dict) else part
            for part in content
            if isinstance(part, (str, dict))
        )
    if not isinstance(content, str) or len(content) > 150_000:
        raise ValueError("invalid structured response size or type")
    text = content.strip()
    fenced = re.fullmatch(r"```(?:json)?\s*([\s\S]*?)\s*```", text, flags=re.IGNORECASE)
    return schema.model_validate_json(fenced.group(1) if fenced else text)
