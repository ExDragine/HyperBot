# ruff: noqa: S101

import asyncio
from types import SimpleNamespace

import pytest
from nonebot.adapters.milky.exception import ActionFailed
from pydantic_ai import BinaryContent
from pydantic_ai.usage import RunUsage, UsageLimits

from core.capabilities.tool_registry import tool
from core.runtime.execution import managed_agent_turn
from core.runtime.pydantic_tools import local_result, native_tool
from core.runtime.tool_errors import AgentBudgetExceeded, ReadFailure, ToolExecutionUncertainError


def test_media_receipt_separates_native_model_content_and_delivery():
    ctx = SimpleNamespace(tool_call_id="capture")
    artifact = object()
    blocks = [{"type": "text", "text": "preview"}, {"type": "image", "base64": "aW1hZ2U=", "mime_type": "image/png"}]
    result = local_result(ctx, "capture", blocks, artifact=artifact)
    text, image = result.return_value
    assert text == "preview"
    assert isinstance(image, BinaryContent) and image.data == b"image"
    assert result.metadata.message.artifact is artifact
    assert local_result(ctx, "send_image", "sent", artifact=artifact).return_value == "sent"


async def invoke(req, fn, *, read_only=False):
    name = req.tool_call["name"]

    async def action(text: str = ""):
        return await fn(req)

    action.__name__ = name
    turn = SimpleNamespace(state={}, failure_hints={}, read_only_tools={name} if read_only else set())
    ctx = SimpleNamespace(deps=None, usage=RunUsage(), tool_call_id=req.tool_call["id"])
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

    with pytest.raises(ReadFailure) as failure:
        await invoke(request("lookup"), fail, read_only=True)
    assert calls == [1]
    assert "参数" in str(failure.value)
    assert "secret" not in str(failure.value)
    assert "/private" not in str(failure.value)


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

    with (
        caplog.at_level("WARNING", logger="core.runtime.tool_errors"),
        pytest.raises(ToolExecutionUncertainError) as raised,
    ):
        await invoke(req, fail)

    assert calls == [1]
    assert str(raised.value) == "send_plain_text"
    records = [r for r in caplog.records if r.name == "core.runtime.tool_errors"]
    assert len(records) == 1
    log = records[0].getMessage()
    assert "milky_retcode=1200" in log and "消息过长" in log
    assert not any(value in log for value in ("private message", "private-key", "private-data"))


@pytest.mark.parametrize(("status", "header", "expected"), [
    (408, None, 0.5), (503, None, 0.5), (502, "3", 3), (500, "90", None),
    (429, "2", 2), (429, "0", 0.5), (429, "NaN", None), (429, None, None),
    (429, "-1", None), (429, "999", None), (429, "bad date", None),
    (401, "1", None), (403, None, None), (404, None, None), (400, None, None),
])
def test_retry_classification(status, header, expected):
    from core.capabilities.tool_registry import ToolHTTPError
    from core.runtime.tool_errors import retry_delay

    headers = {"Retry-After": header} if header is not None else {}
    exc = ToolHTTPError(SimpleNamespace(status_code=status, headers=headers))
    assert retry_delay(exc, 0) == expected
    assert retry_delay(exc, 2) is None


def test_platform_credential_and_protocol_errors_are_not_network_retries():
    from nonebot.adapters.milky.exception import InvalidAccessToken, NetworkError, UnsupportedApi

    from core.runtime.tool_errors import retry_delay

    assert retry_delay(NetworkError(), 0) == 0.5
    assert retry_delay(InvalidAccessToken(), 0) is None
    assert retry_delay(UnsupportedApi(), 0) is None


@pytest.mark.asyncio
async def test_mcp_transport_does_not_infer_read_grants_from_names(monkeypatch):
    from core.capabilities.mcp import BridgeClient
    from core.runtime import tool_errors

    client = BridgeClient({"url": "https://example.test/mcp"}, tools=[])
    waits, calls = [], []
    async def wait(delay):
        waits.append(delay)

    async def fail(name, args):
        calls.append(name)
        raise ConnectionResetError("private address")

    ctx = SimpleNamespace(deps=None, usage=RunUsage())
    monkeypatch.setattr(tool_errors.asyncio, "sleep", wait)
    for name in ("web_search_exa", "get_unregistered"):
        with pytest.raises(ToolExecutionUncertainError):
            await client.process(ctx, fail, name, {})
    assert not waits and calls == ["web_search_exa", "get_unregistered"]


@pytest.mark.asyncio
async def test_cancelling_backoff_stops_before_second_attempt(monkeypatch):
    from core.runtime import tool_errors

    calls = []
    async def fail(_):
        calls.append(1)
        raise TimeoutError()

    async def cancel(_):
        raise asyncio.CancelledError

    monkeypatch.setattr(tool_errors.asyncio, "sleep", cancel)
    with pytest.raises(asyncio.CancelledError):
        await invoke(request("lookup"), fail, read_only=True)
    assert calls == [1]


@pytest.mark.asyncio
@pytest.mark.parametrize(("limit", "waits", "attempts"), [(2, 0, 1), (3, 1, 1), (4, 1, 2)])
async def test_read_retry_reserves_itself_and_rechecks_usage_after_backoff(monkeypatch, limit, waits, attempts):
    from core.runtime import tool_errors

    # Outside an SDK batch there is no reservation, but the current call is still in flight.
    usage = RunUsage(tool_calls=1)
    ctx = SimpleNamespace(usage=usage, usage_limits=UsageLimits(tool_calls_limit=limit))
    calls = []
    delays = []

    async def timeout():
        calls.append(1)
        raise TimeoutError

    async def another_call_finishes(delay):
        delays.append(delay)
        usage.incr(RunUsage(tool_calls=1))

    monkeypatch.setattr(tool_errors, "asyncio", SimpleNamespace(sleep=another_call_finishes))
    with pytest.raises(ReadFailure):
        await tool_errors.invoke_tool(ctx, "lookup", {}, timeout, read_only=True)
    assert (len(delays), len(calls)) == (waits, attempts)
    # Only completed calls and actual intermediate attempts have been charged here.
    assert usage.tool_calls == 1 + waits + (attempts - 1)


@pytest.mark.asyncio
async def test_error_words_in_normal_data_do_not_trigger_retry():
    async def search(_):
        return "聊天历史中提到：消息搜索失败，请稍后重试。"

    result = await invoke(request("search_messages"), search, read_only=True)
    assert result.status == "success" and "搜索失败" in result.content
