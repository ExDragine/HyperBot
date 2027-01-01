"""Exercise the QQ history budget with the Harness outside the test stubs."""

# ruff: noqa: S101

import subprocess
import sys
from pathlib import Path


def test_real_qq_agent_reads_bounded_history_from_each_request(tmp_path):
    (tmp_path / "env.toml").write_text('''
config_version = 2
[agent]
runtime = "pydantic_ai"
[models]
basic_model = "gpt-4o-mini"
advanced_model = "gpt-4o"
[sessions]
history_max_tokens = 128
''', encoding="utf-8")
    script = r'''
import asyncio
import os
import sys
sys.path.insert(0, sys.argv[1])
os.environ.setdefault('NICKNAME', '["Test"]')

from test.integration.scripted_model import answer, scripted_model, pai
from pydantic_ai import Agent, Conversation
from core.contracts import ConversationRef
from core.runtime import cognitive
from core.runtime.session_context import QQ_TRIGGER_ID_PREFIX
from core.infrastructure.database import MessageDatabase

observed = []
conversations = []
run = Agent.run
async def track(self, *args, **kwargs):
    conversation = kwargs.get("conversation")
    assert isinstance(conversation, Conversation)
    assert "message_history" not in kwargs and "conversation_id" not in kwargs
    conversations.append(conversation)
    return await run(self, *args, **kwargs)
Agent.run = track
def observe(names, parts):
    observed.append([("user" if isinstance(p,pai.UserPromptPart) else "assistant", p.content) for p in parts if isinstance(p,(pai.UserPromptPart,pai.TextPart)) and not str(p.content).startswith("<system>Budget remaining:")])

cognitive.create_agent_model = lambda **kw: scripted_model(observe=observe, responses=[answer(content='final')])

async def main():
    MessageDatabase()
    from core.adapters.milky.bindings.milky_services import MilkyServices
    agent = cognitive.ChatEngine(qq_services=MilkyServices())

    async def turn(number, history):
        current = {'role': 'user', 'content': f'current {number}', 'id': f'{QQ_TRIGGER_ID_PREFIX}{number}'}
        result = await agent.chat_agent(
            [*history, current], user_id='10', user_name='test',
            group_id=20, conversation=ConversationRef('qq', '99', 'group', '20'),
            allow_local_tools=False, allow_native_web_search=False, include_messages=True,
        )
        assert result['status'] == 'success', result
        assert [m.text for m in result['response']['messages'] if m.role == 'assistant'] == ['final'], result

    await turn(10, [
        {'role': 'user', 'content': 'old question ' + 'x ' * 1000},
        {'role': 'assistant', 'content': 'old answer'},
        {'role': 'user', 'content': 'recent question', 'id': 'recent-user'},
        {'role': 'assistant', 'content': 'confirmed answer', 'id': 'recent-reply'},
    ])
    await turn(11, [])
    await turn(12, [
        {'role': 'user', 'content': 'current 12'},
        {'role': 'user', 'content': 'unanswered'},
        {'role': 'user', 'content': 'never replay this', 'context_source': 'pinned_skill'},
    ])
    assert len({c.conversation_id for c in conversations}) == 1
    assert [len(c.messages) for c in conversations] == [2, 0, 2]
    assert all(c.usage.requests == 0 for c in conversations)
    assert [item for item in observed[0] if item[0] != 'system'] == [
        ('user', 'recent question'), ('assistant', 'confirmed answer'), ('user', 'current 10'),
    ], observed[0]
    assert [item for item in observed[1] if item[0] != 'system'] == [('user', 'current 11')], observed[1]
    assert observed[2] == [
        ('user', 'current 12'), ('user', 'unanswered'), ('user', 'current 12')
    ], observed[2]

asyncio.run(main())
'''
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", script, str(Path(__file__).resolve().parents[2])],
        cwd=tmp_path, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
