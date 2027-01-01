# ruff: noqa: S101
import pytest
from pydantic_ai import Agent
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai_harness import DetectLoops
from pydantic_ai_harness.detect_loops import LoopDetectedError

from core.runtime.harness_profiles import repetition_guard


def test_each_turn_gets_its_own_repetition_guard():
    guard = repetition_guard()
    assert isinstance(guard, DetectLoops)
    assert guard is not repetition_guard()


@pytest.mark.asyncio
@pytest.mark.parametrize("changing", [True, False])
async def test_read_polling_only_stops_when_stalled(changing):
    seen = []

    async def lookup() -> str:
        return str(len(seen)) if changing else "unchanged"

    async def request(messages, info):
        seen.append(str(messages))
        if len(seen) > 6:
            return ModelResponse(parts=[TextPart("done")])
        return ModelResponse(parts=[ToolCallPart("lookup", {}, tool_call_id=f"poll-{len(seen)}")])

    agent = Agent(FunctionModel(request), tools=[lookup], capabilities=[repetition_guard({"lookup"})])
    if changing:
        assert (await agent.run("poll")).output == "done"
    else:
        with pytest.raises(LoopDetectedError):
            await agent.run("poll")
        assert "同一只读查询" in seen[3]
