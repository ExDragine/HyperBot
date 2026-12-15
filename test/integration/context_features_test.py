# ruff: noqa: S101
"""Exercise real Deep Agents defaults in an isolated process without provider calls."""

import subprocess
import sys
from pathlib import Path


def test_summary_prefix_file_search_and_skill_catalog(tmp_path):
    script = r'''
import asyncio
import sys
sys.path.insert(0, sys.argv[1])
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from utils.agents.skill_tools import TurnSkillsMiddleware
from utils.agents.workspace import SKILLS_BACKEND_PATH, build_agent_backend

async def main():
    backend = build_agent_backend("sandbox", "context")
    model = FakeMessagesListChatModel(responses=[])
    from deepagents.middleware.skills import SkillsMiddleware
    from deepagents.middleware.summarization import create_summarization_middleware
    from deepagents.middleware.filesystem import FilesystemMiddleware

    # Exercise the defaults used by create_deep_agent, without a second summarizer.
    from langchain.agents.middleware import ModelRequest, ModelResponse
    from langchain_core.messages import HumanMessage, AIMessage, SystemMessage
    summary = create_summarization_middleware(model, backend)
    summary._should_summarize = lambda *_: True
    summary._determine_cutoff_index = lambda _: 2
    history = [HumanMessage("first"), AIMessage("reply"), HumanMessage("next")]
    request = ModelRequest(model=model, messages=history, system_message=SystemMessage("stable prefix"))
    calls = []
    async def handle(req):
        calls.append(req)
        return ModelResponse(result=[AIMessage("summary" if len(calls) == 1 else "answer")])
    await summary.awrap_model_call(request, handle)
    assert len(calls) == 2
    assert calls[0].system_message == request.system_message
    assert calls[0].messages[:-1] == history
    assert "summary" in str(calls[1].messages)
    fs = FilesystemMiddleware(backend=backend)
    grep = next(t for t in fs.tools if t.name == "grep")
    assert "ignore_case" in grep.args
    backend.write("/case.txt", "HyperBot")
    hit = await backend.agrep("hyperbot", path="/case.txt", ignore_case=True)
    assert hit.matches, hit
    assert not (await backend.agrep("hyperbot", path="/case.txt")).matches

    compact = TurnSkillsMiddleware(backend=backend, sources=[SKILLS_BACKEND_PATH])
    standard = SkillsMiddleware(backend=backend, sources=[SKILLS_BACKEND_PATH])
    news = SkillsMiddleware(backend=backend, sources=["/skills/daily-news"])
    loaded = (await news.abefore_agent({}, None, {}))["skills_metadata"]
    assert [s["name"] for s in loaded] == ["daily-news"]
    catalog = (await standard.abefore_agent({}, None, {}))["skills_metadata"]
    original = standard.format_skills_list(catalog)
    short = compact.format_skills_list(catalog)
    assert len(short) < len(original) and "/skills/<技能名>/SKILL.md" in short
    assert all(s["description"] in short for s in catalog)
    custom = dict(catalog[0], path="/extensions/custom/SKILL.md", allowed_tools=["probe"])
    assert standard.format_skills_list([custom]) in compact.format_skills_list([custom, catalog[1]])

asyncio.run(main())
'''
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", script, str(Path(__file__).resolve().parents[2])],
        cwd=tmp_path, capture_output=True, text=True, timeout=45,
    )
    assert result.returncode == 0, result.stdout + result.stderr
