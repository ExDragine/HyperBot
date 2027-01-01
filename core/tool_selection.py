"""Stable tool order and object-identity based read-only grants."""

from typing import Any


def _named_item_key(item: Any) -> tuple[str, str]:
    """Return a deterministic sort key for tools and subagent specs."""
    name = item.get("name", "") if isinstance(item, dict) else getattr(item, "name", "")
    normalized = str(name)
    return normalized.casefold(), normalized


def _stable_named_items(items) -> list:
    """Keep provider-visible tool/subagent arrays stable across requests."""
    return sorted(items, key=_named_item_key)


def _merge_named_items(*groups) -> list:
    """Merge tool-like values by public name while preserving stable order."""

    merged = []
    seen: set[tuple[str, str]] = set()
    for group in groups:
        for item in group:
            key = _named_item_key(item)
            if key in seen:
                continue
            seen.add(key)
            merged.append(item)
    return _stable_named_items(merged)


def _read_only_tools(available_tools: list, registry) -> frozenset[str]:
    # A tool name supplied by an adapter is not evidence of idempotence.
    if not available_tools or not callable(check := getattr(registry, "is_read_only_tool", None)):
        return frozenset()
    return frozenset(item.name for item in available_tools if check(item))
