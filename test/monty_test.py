# ruff: noqa: S101
import pytest

from core.capabilities.tool_registry import ToolFailure


@pytest.mark.asyncio
async def test_monty_isolated_calculations(load_tool_module):
    run = load_tool_module("monty").monty_calculate
    assert await run("x = [1, 2, 3]\nprint(sum(x))") == "6\n"
    for code in (
        "print(x)",
        "print(open('env.toml').read())",
        "import socket",
        "print('x'*4097)",
        "while True: pass",
        "a" * 8193,
        "print(send_group_message())",
    ):
        assert isinstance(await run(code), ToolFailure), code
    assert await run("print(6 * 7)") == "42\n"
