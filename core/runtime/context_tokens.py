"""Offline context accounting. Never cache conversation text or download vocabularies."""

import hashlib
import json
import logging
import os
import tempfile
from collections.abc import Callable
from functools import lru_cache
from importlib import import_module
from pathlib import Path

from pydantic_ai import messages as pai

logger = logging.getLogger(__name__)
_HASHES = {
    "o200k_base": "446a9538cb6c348e3516120d7c08b09f57c36495e2acfffe59a5bf8b0cfb1a2d",
    "cl100k_base": "223921b76ee99bde995b7ff738513eef100fb51d18c93597a113bcffe865b2a7",
}


@lru_cache(maxsize=16)
def _encoder(model: str) -> Callable[[str], int] | None:
    """Use a configured local tokenizer or a verified, already cached tiktoken vocabulary."""
    try:
        if path := os.getenv("HYPERBOT_TOKENIZER_JSON"):
            from core.infrastructure.configs import current_config

            if model and model == current_config().ADVAN_MODEL:
                try:
                    tokenizers = import_module("tokenizers")
                except ImportError:
                    logger.warning("未安装或无法加载 local-tokenizer，改用字符估算")
                    return None

                tokenizer = tokenizers.Tokenizer.from_file(path).compile()
                return lambda text: len(
                    tokenizer.encode(text, add_special_tokens=False, padding=None, truncation=None).ids
                )
        if not model.startswith(("gpt-", "o1", "o3", "o4")):
            return None
        import tiktoken

        try:
            name = tiktoken.encoding_name_for_model(model)
        except KeyError:
            name = "o200k_base"
        cache = os.getenv("TIKTOKEN_CACHE_DIR", os.getenv("DATA_GYM_CACHE_DIR", tempfile.gettempdir() + "/data-gym-cache"))
        if cache and name in _HASHES:
            url = f"https://openaipublic.blob.core.windows.net/encodings/{name}.tiktoken"
            file = Path(cache) / hashlib.sha1(url.encode(), usedforsecurity=False).hexdigest()
            if file.is_file() and hashlib.sha256(file.read_bytes()).hexdigest() == _HASHES[name]:
                encoding = tiktoken.get_encoding(name)
                return lambda text: len(encoding.encode_ordinary(text))
    except Exception:
        logger.warning("本地分词器不可用，改用字符估算")
    return None


def text_tokens(text: str, model: str = "") -> int:
    encoder = _encoder(model)
    if encoder and len(text) <= 100_000:
        try:
            return encoder(text)
        except Exception:
            logger.debug("分词失败，使用字符估算")
    # Allow one token per non-ASCII character, three ASCII characters per token.
    ascii_chars = len(text) if text.isascii() else sum(map(str.isascii, text))
    return len(text) - ascii_chars + (ascii_chars + 2) // 3


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


@lru_cache(maxsize=512)
def _schema_tokens(schema: str, model: str) -> int:
    return text_tokens(schema, model)


def tool_tokens(tools, model: str = "") -> int:
    total = 0
    for tool in tools or ():
        if isinstance(tool, dict):
            schema = tool
        elif hasattr(tool, "parameters_json_schema"):
            schema = {"name": tool.name, "description": tool.description, "parameters": tool.parameters_json_schema}
        else:
            schema = {key: getattr(tool, key, None) for key in ("name", "description", "args")}
        total += _schema_tokens(_json(schema), model)
    return total


def field(message, key, default=None):
    return message.get(key, default) if isinstance(message, dict) else getattr(message, key, default)


def native_inputs(messages):
    """Read only the fields used by accounting. Never encode files or replay this view."""
    for message in messages:
        if isinstance(message, pai.ModelResponse):
            if message.state == "suspended":
                continue
            text = message.text or ""
            # Include replayed thinking text but never send signatures to the tokenizer.
            thinking = message.thinking
            yield {
                "role": "assistant", "content": [thinking, text] if thinking else text,
                "tool_calls": [{"name": c.tool_name, "args": c.args_as_dict(), "id": c.tool_call_id}
                               for c in message.tool_calls],
            }
            continue
        for part in message.parts:
            if isinstance(part, pai.ToolReturnPart):
                yield {"role": "tool", "content": part.content, "tool_call_id": part.tool_call_id}
            elif isinstance(part, pai.RetryFeedbackPart):
                role = "system" if isinstance(part.source, pai.OperatorSource) else "user"
                yield {"role": role, "content": part.content}
            elif isinstance(part, (pai.UserPromptPart, pai.SystemPromptPart, pai.CompactionPart)):
                source = getattr(part, "context_source", None)
                if isinstance(part.content, str) and '<pyai:context id="capability:' in part.content:
                    source = "skill"
                yield {
                    "role": "user" if isinstance(part, pai.UserPromptPart) else "system",
                    "content": part.content or "", "context_source": source, "id": getattr(part, "source_id", None),
                }


def message_tokens(message, model: str = "") -> int:
    content = field(message, "content", "")
    total = 4
    for block in content if isinstance(content, (tuple, list)) else [content]:
        if isinstance(block, str):
            total += text_tokens(block, model)
        elif isinstance(block, pai.TextContent):
            total += text_tokens(block.content, model)
        elif isinstance(block, pai.BinaryContent):
            total += 256
        elif isinstance(block, dict) and isinstance(block.get("text"), str):
            total += text_tokens(block["text"], model)
        elif field(block, "type") in {"image_url", "image", "input_image", "audio", "input_audio", "video", "file"}:
            total += 256  # Placeholder, independent of base64 transport size.
        else:
            total += text_tokens(_json(block), model)
    if (calls := field(message, "tool_calls")) and not (
        isinstance(content, list) and any(field(b, "type") in {"tool_use", "tool_call"} for b in content)
    ):
        total += text_tokens(_json(calls), model)
    if call_id := field(message, "tool_call_id"):
        total += text_tokens(str(call_id), model)
    return total


def context_breakdown(messages, tools, model: str) -> dict[str, int]:
    """Classify final model inputs, including calls made after tool execution."""
    counts = dict.fromkeys(("system", "history", "skills", "current", "tool_results", "assistant"), 0)
    counts["tools"] = tool_tokens(tools, model)
    skill_calls = set()
    for message in messages:
        role = field(message, "role")
        mid = field(message, "id") or ""
        if role == "assistant":
            # Call ids may be reused by a later model response.
            skill_calls.clear()
        for call in field(message, "tool_calls", []) or []:
            args = field(call, "args") or {}
            path = str(field(args, "path") or field(args, "file_path") or "")
            if field(call, "name") == "load_capability" or (
                field(call, "name") == "read_file" and path.startswith(("/skills/", "skills/", "./skills/"))
            ):
                skill_calls.add(field(call, "id"))
        if field(message, "context_source") in {"pinned_skill", "skill"}:
            key = "skills"
        elif role == "system":
            key = "system"
        elif mid.startswith(("qq:session:turn:", "qq:session:reply:", "qq:group:turn:")):
            key = "history"
        elif role == "tool":
            key = "skills" if field(message, "tool_call_id") in skill_calls else "tool_results"
        elif role == "assistant":
            key = "assistant"
        else:
            key = "current"
        counts[key] += message_tokens(message, model)
    return counts
