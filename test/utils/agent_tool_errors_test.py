# ruff: noqa: S101

import asyncio
from types import SimpleNamespace

import pytest
from nonebot.adapters.milky.exception import ActionFailed

from utils.agents.execution import managed_agent_turn
from utils.agents.pydantic_tools import native_tool
from utils.agents.tool_errors import AgentBudgetExceeded, ToolExecutionUncertainError
from utils.tool_registry import tool


async def invoke(req, fn, *, read_only=False):
    name = req.tool_call["name"]

    async def action(text: str = ""):
        return await fn(req)

    action.__name__ = name
    turn = SimpleNamespace(config={}, state={}, read_only_tools={name} if read_only else set())
    ctx = SimpleNamespace(deps=None, tool_call_id=req.tool_call["id"])
    result = await native_tool(tool(action), turn).function(ctx, **req.tool_call["args"])
    return result.metadata.message


def request(name):
    return SimpleNamespace(tool=None, tool_call={"name": name, "id": "call-1", "args": {}})


@pytest.mark.asyncio
async def test_query_error_is_sanitized_and_not_retried():
    calls = []

    async def fail(_request):
        calls.append(1)
        raise ValueError("secret-api-key /private/file")

    message = await invoke(request("lookup"), fail, read_only=True)
    assert calls == [1]
    assert message.status == "error"
    assert message.tool_call_id == "call-1"
    assert "参数" in message.content
    assert "secret" not in message.content
    assert "/private" not in message.content


@pytest.mark.asyncio
async def test_write_failure_halts_instead_of_inviting_repeat():
    calls = []

    async def fail(_request):
        calls.append(1)
        raise TimeoutError("platform response with secrets")

    @managed_agent_turn
    async def turn(messages, user_id, user_name, group_id=None):
        await invoke(request("delete_group_file"), fail)
        raise AssertionError("must not continue")

    result = await turn([], "1", "User")
    assert calls == [1]
    assert result["error_code"] == "tool_execution_uncertain"
    assert "核实" in result["response"]["messages"][0].content
    assert "secrets" not in str(result)


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [
    asyncio.CancelledError(),
    AgentBudgetExceeded("limit"),
    ToolExecutionUncertainError("write"),
])
async def test_control_flow_and_budget_errors_propagate(error):
    async def fail(_request):
        raise error

    with pytest.raises(type(error)):
        await invoke(request("read_file"), fail, read_only=True)


@pytest.mark.asyncio
async def test_milky_write_logs_redacted_response_without_retry_or_model_exposure(caplog):
    calls = []
    req = request("send_plain_text")
    req.tool_call["args"] = {"text": "private message"}

    async def fail(_request):
        calls.append(1)
        raise ActionFailed(status="failed", retcode=1200, message="消息过长 private message api_key=private-key",
                           data={"secret": "private-data"})

    with caplog.at_level("WARNING", logger="utils.agents.tool_errors"):
        with pytest.raises(ToolExecutionUncertainError) as raised:
            await invoke(req, fail)

    assert calls == [1]
    assert str(raised.value) == "send_plain_text"
    records = [r for r in caplog.records if r.name == "utils.agents.tool_errors"]
    assert len(records) == 1
    log = records[0].getMessage()
    assert "milky_retcode=1200" in log and "消息过长" in log
    assert not any(value in log for value in ("private message", "private-key", "private-data"))
