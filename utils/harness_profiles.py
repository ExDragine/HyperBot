"""Shared per-run Harness controls and optional graph settings."""

from pydantic_ai_harness import DetectLoops

FRONTIER_HARNESS_PROVIDERS = ("openai", "anthropic", "google_genai", "deepseek")


def register_frontier_harness_profiles() -> None:
    """Disable the redundant auto-added general-purpose subagent."""
    from deepagents import (
        GeneralPurposeSubagentProfile,
        HarnessProfile,
        register_harness_profile,
    )

    profile = HarnessProfile(
        general_purpose_subagent=GeneralPurposeSubagentProfile(enabled=False),
    )
    for provider in FRONTIER_HARNESS_PROVIDERS:
        register_harness_profile(provider, profile)


def repetition_guard() -> DetectLoops:
    """Stop repeated identical calls without penalizing identical text or receipts."""
    return DetectLoops(
        action="error", repeated_call_threshold=5, repeated_parallel_call_threshold=5,
        repeated_result_threshold=None, alternating_calls_threshold=None, repeated_text_threshold=None,
        stream_detector=None,
    )
