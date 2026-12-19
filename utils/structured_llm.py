"""Provider-aware structured calls without Agent loops or decision-only settings."""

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


async def structured_call(
    *, model: str, provider: str, schema: type[BaseModel], system_prompt: str,
    user_prompt: str, timeout: int, extra_body: dict | None = None,
    tag: str = "hyperbot:news",
):

    kwargs = {
        "model": model, "provider": provider, "streaming": False, "max_retries": 0,
        "timeout": timeout, "max_tokens": 8192, "tags": [tag],
    }
    if extra_body:
        kwargs["extra_body"] = extra_body
    from utils.agents.pydantic_auxiliary import run_auxiliary
    return await run_auxiliary(kwargs, system_prompt, user_prompt, schema=schema, component=tag.removeprefix("hyperbot:"))
