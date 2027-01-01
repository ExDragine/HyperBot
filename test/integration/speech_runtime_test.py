# ruff: noqa: S101
"""Pydantic AI Harness contracts, without model downloads or QQ writes."""

import os
import subprocess
import sys
from pathlib import Path


def test_real_agent_sends_speech_as_one_automatic_audio_artifact(tmp_path):
    script = r"""
import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, sys.argv[1])
import nonebot
nonebot.init(driver='~fastapi', log_level='ERROR')
nonebot.require('nonebot_plugin_alconna')

from test.integration.scripted_model import answer, scripted_model, pai
from tools import speech as speech_tool
from core.runtime import cognitive
from test.configuration import overrides
from core.infrastructure.configs import SpeechSynthesisConfig
from core.infrastructure.media.speech_synthesis import SynthesizedSpeech

calls = []
async def synthetic_speech(text, *, settings):
    calls.append((text, settings.enabled))
    return SynthesizedSpeech(b'wav', b'\x02#!SILK_V3voice', 0.2, 0.3)
speech_tool.synthesize_speech = synthetic_speech

async def main():
    overrides().ADVAN_MODEL = 'contract-model'
    overrides().SPEECH_SYNTHESIS = SpeechSynthesisConfig(enabled=True, backend='openai')
    overrides().PAINT_WHITELIST_MODE = False
    overrides().PAINT_BLACKLIST_PERSON_LIST = []
    overrides().PAINT_BLACKLIST_GROUP_LIST = []
    overrides().AGENT_JOB_TIMEOUT_SECONDS = 20
    overrides().AGENT_MODEL_CALL_LIMIT = 3
    overrides().AGENT_TOOL_CALL_LIMIT = 5
    from core.runtime.pydantic_tools import native_tool
    properties = native_tool(speech_tool.get_speech, None).tool_def.parameters_json_schema['properties']
    assert set(properties) == {'text'}, properties
    model = scripted_model(responses=[
        answer(content='', tool_calls=[{'name': 'get_speech', 'args': {'text': 'hello'}, 'id': 'voice-1'}]),
        answer(content='voice ready'),
    ])
    cognitive.create_agent_model = lambda **kwargs: model
    cognitive.agent_tools = SimpleNamespace(restricted_tools=[])
    agent = object.__new__(cognitive.ChatEngine)
    agent.tools = [speech_tool.get_speech]
    agent.document_subagent = None
    agent.working_dir = str(Path.cwd() / 'sandbox')
    agent.load_system_prompt = lambda group_id: 'Read the requested text aloud.'
    result = await agent.chat_agent(
        [{'role': 'user', 'content': 'Read hello aloud'}],
        user_id='contract', user_name='Contract',
    )
    assert calls == [('hello', True)], calls
    assert result['status'] == 'success' and len(result['artifacts']) == 1, result
    artifact = result['artifacts'][0]
    assert artifact.kind == 'audio' and artifact.data == b'\x02#!SILK_V3voice', artifact
    from core.adapters.milky.bindings.qq import qq_artifact_messages
    from core.runtime.artifacts import result_artifacts
    assert result_artifacts(result) == (artifact,) and artifact.caption == 'AI 合成语音'
    messages = qq_artifact_messages([artifact])
    assert len(messages) == 2 and str(messages[0]) == 'AI 合成语音', messages
    assert 'torch' not in sys.modules and 'onnxruntime' not in sys.modules

asyncio.run(main())
"""
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", script, str(Path(__file__).resolve().parents[2])],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={**os.environ, "PYTHONUTF8": "1"},
        timeout=45,
    )
    assert result.returncode == 0, result.stdout + result.stderr
