# ruff: noqa: S101
from pydantic_ai_harness import DetectLoops

from utils.harness_profiles import repetition_guard


def test_each_turn_gets_its_own_repetition_guard():
    guard = repetition_guard()
    assert isinstance(guard, DetectLoops)
    assert guard is not repetition_guard()
