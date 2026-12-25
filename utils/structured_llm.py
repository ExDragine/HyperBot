"""Parse plain or fenced JSON from auxiliary model responses."""

import re

from pydantic import BaseModel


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
