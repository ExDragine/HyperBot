"""Shared per-run Harness controls."""

from pydantic_ai_harness import DetectLoops


def repetition_guard() -> DetectLoops:
    """Stop repeated identical calls without penalizing identical text or receipts."""
    return DetectLoops(
        action="error", repeated_call_threshold=5, repeated_parallel_call_threshold=5,
        repeated_result_threshold=None, alternating_calls_threshold=None, repeated_text_threshold=None,
        stream_detector=None,
    )
