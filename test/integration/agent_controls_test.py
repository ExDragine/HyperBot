# ruff: noqa: S101
"""Pydantic AI Harness contracts, independent of unit-test stubs."""

import subprocess
import sys
from pathlib import Path


def test_real_agent_limits_errors_and_nested_usage(tmp_path):
    script = r'''
import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
sys.path.insert(0, sys.argv[1])

from pydantic_ai.usage import RequestUsage
from test.integration.scripted_model import answer, scripted_model
from core.capabilities.tool_registry import tool
from core.runtime import cognitive
from test.configuration import overrides

def message(content='', tools=None, tokens=10):
    reply = answer(content, tool_calls=tools or [])
    reply.usage = RequestUsage(input_tokens=tokens, output_tokens=2, cache_read_tokens=3)
    return reply

calls = []
@tool
async def get_recent_conversation() -> str:
    """Read a synthetic conversation."""
    calls.append('read')
    raise RuntimeError('secret-api-key and private-user-content')

@tool
async def web_search_exa() -> str:
    """Search synthetic web evidence."""
    calls.append('search')
    raise RuntimeError('429 secret-search-api-key')

@tool
async def search_messages() -> str:
    """A retryable memory lookup that never succeeds."""
    calls.append('timeout')
    raise TimeoutError('secret-timeout')

@tool
async def change_file() -> str:
    """Change a synthetic file."""
    calls.append('write')
    raise TimeoutError('secret-platform-token')

@tool
async def lookup() -> str:
    """Read synthetic data."""
    calls.append('lookup')
    return 'result'

def tool_call(name, identifier='call'):
    return {'name': name, 'args': {}, 'id': identifier}

async def run(responses, tools):
    model = scripted_model(responses)
    cognitive.create_agent_model = lambda **kwargs: model
    cognitive.agent_tools = SimpleNamespace(
        restricted_tools=[],
        is_read_only_tool=lambda item: any(item is t for t in (get_recent_conversation, web_search_exa, search_messages)),
    )
    overrides().ADVAN_MODEL = 'contract-model'
    overrides().AGENT_JOB_TIMEOUT_SECONDS = 20
    agent = object.__new__(cognitive.ChatEngine)
    agent.tools = tools
    agent.document_subagent = {
        "model": scripted_model([message("child", tokens=7)]), "system_prompt": "Read documents",
        "middleware": [], "description": "Analyze documents", "name": "document-agent",
    }
    agent.working_dir = str(Path.cwd() / 'sandbox')
    agent.load_system_prompt = lambda group_id: 'Answer the current request.'
    return await agent.chat_agent([{'role': 'user', 'content': 'help'}], user_id='contract', user_name='Contract')

async def main():
    overrides().AGENT_MODEL_CALL_LIMIT = 1
    result = await run([message(tools=[tool_call('lookup')]), message('unreachable')], [lookup])
    assert result['error_code'] == 'budget_exceeded', result
    assert result['usage']['model_calls'] == 1, result
    assert result['usage']['input_tokens'] == 10, result
    assert calls == [], calls  # The final request cannot dispatch tools.

    calls.clear()
    overrides().AGENT_MODEL_CALL_LIMIT = 5
    overrides().AGENT_TOOL_CALL_LIMIT = 1
    result = await run([message(tools=[tool_call('lookup', 'one'), tool_call('lookup', 'two')])], [lookup])
    assert result['error_code'] == 'budget_exceeded', result
    assert len(calls) <= 1, calls

    calls.clear()
    overrides().AGENT_TOOL_CALL_LIMIT = 10
    result = await run([message(tools=[tool_call('get_recent_conversation')]), message('query unavailable')], [get_recent_conversation])
    assert result['status'] == 'success', result
    assert result['usage']['model_calls'] == 2, result
    assert calls == ['read'], calls
    assert 'secret' not in str(result), result

    calls.clear()
    result = await run([message(tools=[tool_call('change_file')]), message('must not execute')], [change_file])
    assert result['error_code'] == 'tool_execution_uncertain', result
    assert result['usage']['model_calls'] == 1, result
    assert calls == ['write'], calls
    assert 'secret' not in str(result), result

    calls.clear()
    result = await run([message(tools=[tool_call('web_search_exa')]), message('search limited')], [web_search_exa])
    assert result['status'] == 'success', result
    assert result['usage']['model_calls'] == 2, result
    assert {row['component'] for row in result['usage']['models']} == {'main'}, result
    assert calls == ['search'], calls
    assert 'secret' not in str(result), result

    calls.clear()
    overrides().AGENT_TOOL_CALL_LIMIT = 1
    result = await run([message(tools=[tool_call('web_search_exa', 'one'), tool_call('web_search_exa', 'two')])], [web_search_exa])
    assert result['error_code'] == 'budget_exceeded', result
    assert len(calls) <= 1, calls
    overrides().AGENT_TOOL_CALL_LIMIT = 10

    # Leave room for the second call, even if the first call wants to retry.
    for budget in (2, 3, 4):
        calls.clear()
        overrides().AGENT_TOOL_CALL_LIMIT = budget
        result = await run([message(tools=[tool_call('search_messages','slow'), tool_call('lookup','sibling')]),
                            message('partial')], [search_messages, lookup])
        assert result['status'] == 'success', result
        assert calls == ['timeout'] * (budget-1) + ['lookup'], (budget, calls)
        assert result['usage']['tool_calls'] == budget and result['usage']['tool_errors'] == budget-1, result
    overrides().AGENT_TOOL_CALL_LIMIT = 1
    calls.clear()
    result = await run([message(tools=[tool_call('search_messages','slow')]),
                        message(tools=[tool_call('lookup','too-late')])], [search_messages, lookup])
    assert result['error_code'] == 'budget_exceeded' and calls == ['timeout'], result
    overrides().AGENT_TOOL_CALL_LIMIT = 10

    delegate = {"name":"delegate_task","args":{"task":"read note","agent_name":"document-agent"},"id":"child"}
    result = await run([message(tools=[delegate]), message('finished')], [])
    assert result["status"] == "success", result
    assert result['usage']['model_calls'] == 3, result
    assert result['usage']['input_tokens'] == 27, result
    assert result['usage']['output_tokens'] == 6, result
    assert result['usage']['cache_read_tokens'] == 9, result
    assert result['usage']['usage_missing_calls'] == 0, result
    assert {row['component'] for row in result['usage']['models']} == {'main', 'document'}, result

asyncio.run(main())
'''
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", script, str(Path(__file__).resolve().parents[2])],
        cwd=tmp_path, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
