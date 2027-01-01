# ruff: noqa: S101
"""Real Harness coverage for reading, calling, and forgetting tool-bearing skills."""

import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.agent_eval
@pytest.mark.usefixtures("offline_agent_eval")
def test_domain_tools_require_a_skill_read_and_reset_at_the_next_turn(tmp_path):
    script = r'''
import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import create_autospec, patch

sys.path.insert(0, sys.argv[1])

import yaml
from test.integration.scripted_model import answer, exercise, scripted_model
from core.capabilities.tool_registry import LocalQuery
from core.application.qq.group_turn import GroupRun
from core.application.qq.private_turn import PrivateChatRun
from core.runtime.pydantic_runtime import run_pydantic
from core.application.qq.qq_turn import bind_turn
from core.contracts.agent_context import AgentContext
from core.contracts import ConversationRef
from core.contracts.qq import QqServices
from tools import ModuleTools
from core.application.qq.tool_policy import QQ_SKILLS
from core.runtime.workspace import prepare_workspace
from core.providers.deepseek.tools import balance, ocr

TARGET = "get_china_earthquake"
SKILL = "weather-hazards"
SKILL_FILE = f"/skills/{SKILL}/SKILL.md"
DIRECT_TOOLS = {"get_deepseek_api_balance", "deepseek_ocr"}

def tool_call(name, id_, **args):
    return answer(content="", tool_calls=[{"name": name, "args": args, "id": id_}])

calls = []

async def offline_earthquake(url, *, params):
    calls.append(TARGET)
    return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"code": 0, "data": [{"locName": "earthquake-data"}]})

registry = ModuleTools()
query = next(t for t in registry.skill_tools if t.name == TARGET)
assert isinstance(query, LocalQuery) and registry.is_read_only_tool(query)
sys.modules[query.function.__module__].get_http_client = lambda _name: SimpleNamespace(get=offline_earthquake)
manifests = {}
for manifest in (Path(sys.argv[1]) / "skills").glob("*/SKILL.md"):
    frontmatter = yaml.safe_load(manifest.read_text(encoding="utf-8").split("---", 2)[1])
    names = (frontmatter.get("metadata") or {}).get("include_tools", "").split()
    if names:
        manifests[frontmatter["name"]] = set(names)

direct, deferred = registry.split_qq_tools(registry.direct_tools_for(frozenset({"platform:qq"})))
for name in set(QQ_SKILLS.values()):
    assert manifests.pop(name) == {t.name for t in deferred if QQ_SKILLS[registry.tool_metadata[t.name]["module"]] == name}
assert {"get_message", "search_messages", "send_plain_text"} <= {t.name for t in direct}
monty = next(t for t in direct if t.name == "monty_calculate")
assert isinstance(monty, LocalQuery) and registry.is_read_only_tool(monty)
quota = next(t for t in direct if t.name == "get_weekly_quota")
assert registry.is_read_only_tool(quota)
services = [t for t in direct if t.name in DIRECT_TOOLS]
assert {t.name for t in services if registry.is_read_only_tool(t)} == {"get_deepseek_api_balance"}
for options, allowed in [({}, True), ({"addressed": False}, False), ({"scheduled": True}, False)]:
    group = GroupRun("42", 123, bot_id="1", **options)
    assert group.allow_tool(quota.name, {quota.name}, False) is allowed
    assert group.allow_tool("deepseek_ocr", set(), False) is allowed
    assert group.allow_tool("deepseek_ocr", DIRECT_TOOLS, False) is allowed
    assert not group.allow_tool("get_deepseek_api_balance", DIRECT_TOOLS, False)
assert len(direct) + len(deferred) == len(registry.direct_tools)
registered = {item.name for item in registry.subagent_tools["skills"]}
declared = set().union(*manifests.values())
assert declared == registered, (declared - registered, registered - declared)
assert sum(len(names) for names in manifests.values()) == len(registered)
assert {
    "get_static_china_radar", "get_fy4b_satellite_image", "get_fy4b_cloud_map",
    "get_fy4b_geos_cloud_map", "get_himawari_satellite_image",
} <= manifests[SKILL]
assert all(registry.tool_metadata[name]["skill"] == skill for skill, names in manifests.items() for name in names)
assert not declared.intersection(tool.name for tool in registry.direct_tools)
assert not declared.intersection(tool.name for tool in registry.restricted_tools)
assert "ens_professional" not in {tool.name for tool in registry.skill_tools}

visible_steps = []
model = scripted_model(observe=lambda names, parts: visible_steps.append(names), responses=[
    tool_call(TARGET, "before"),
    tool_call("read_file", "read-skill", path=SKILL_FILE),
    tool_call(TARGET, "after"),
    answer("First answer"),
    tool_call(TARGET, "next-turn"),
    answer("Unrelated answer"),
    answer("Pinned answer"),
    answer("Unrelated after pin"),
])
tools = registry.skill_tools
workspace, memory = prepare_workspace("sandbox", "skill-test")
async def invoke(prompt, pins=()):
    return await run_pydantic(
        model=model, tools=services,
        skill_tools=tools, middleware=[], system_prompt="Inspect weather.",
        state={"messages":[{"role":"user","content":prompt}], "pinned_skills": pins},
        context=AgentContext("test", None, None, workspace),
        document=None, memory_dir=memory, profile="qq", allow_local_tools=True, reporter=None,
    )

async def group_query_calls():
    query = next(t for t in registry.direct_tools if t.name == "get_group_info")
    assert isinstance(query, LocalQuery) and registry.is_read_only_tool(query)
    root, group_memory = prepare_workspace("sandbox", "group-123")
    ctx = AgentContext("42", 123, workspace_dir=root, conversation=ConversationRef("qq", "1", "group", "123"))
    lookups = []
    async def group_info(**kwargs):
        lookups.append(kwargs)
        return {"group_name": "current-room"}

    model = scripted_model([
        tool_call(query.name, "cross-room", group_id=456),
        tool_call(query.name, "current-room", no_cache=True),
        answer("done"),
    ])
    with (
        bind_turn(GroupRun("42", 123, bot_id="1", addressed=False)),
        patch("tools.milky_system.require_qq_bot", return_value=SimpleNamespace(get_group_info=group_info)) as bot,
    ):
        result = await run_pydantic(
            model=model, tools=[query], read_only_tools={query.name}, skill_tools=[], middleware=[],
            system_prompt="Use this group only.", state={"messages": [{"role": "user", "content": "查群资料"}]},
            context=ctx, memory_dir=group_memory, document=None, profile="qq", allow_local_tools=True, reporter=None,
        )
    bot.assert_called_once_with(ctx)
    assert lookups == [{"group_id": 123, "no_cache": True}]
    receipts = {m.tool_call_id: m for m in result["messages"] if m.role == "tool"}
    assert receipts["cross-room"].status == "error"
    assert receipts["current-room"].status == "success" and "current-room" in receipts["current-room"].content

async def service_calls():
    host = create_autospec(QqServices, instance=True, spec_set=True)
    host.is_bot_owner.side_effect = lambda user_id: user_id == "42"
    balance.get_provider_profile = lambda _name: {"api_key": ""}
    seen = []
    def observe(names, parts):
        seen.append(names & DIRECT_TOOLS)
    owner_chat = ConversationRef("qq", "1", "private", "42")
    private = scripted_model([
        tool_call("get_deepseek_api_balance", "balance"),
        tool_call("deepseek_ocr", "ocr", file_path="/missing.pdf"),
        answer("done"),
    ], observe=observe)
    with bind_turn(PrivateChatRun("42")):
        result = await exercise(private, services, context=AgentContext(
            "42", workspace_dir=workspace, conversation=owner_chat, qq_services=host,
        ), memory=memory)
    outputs = {m.tool_call_id: m for m in result["messages"] if m.role == "tool"}
    assert outputs["balance"].status == outputs["ocr"].status == "error"
    assert "未配置 DeepSeek API Key" in outputs["balance"].content
    assert json.loads(outputs["ocr"].content)["code"] == "file_not_found"
    assert seen == [DIRECT_TOOLS] * 3

    uploads = []
    async def fake_ocr(data, name, *, purpose):
        uploads.append((data, name, purpose))
        return {"pages": ["page"]}
    ocr.ocr_file = fake_ocr
    root, group_memory = prepare_workspace("sandbox", "group-123")
    Path(group_memory, "note.pdf").write_bytes(b"public")
    chat = ConversationRef("qq", "1", "group", "123")
    ctx = AgentContext("42", 123, workspace_dir=root, conversation=chat,
                       virtual_roots={"/memory/group-123/": group_memory})
    seen.clear()
    with bind_turn(GroupRun("42", 123, bot_id="1", addressed=False)):
        await exercise(scripted_model([answer("ok")], observe=observe), services, context=ctx, memory=group_memory)
    assert seen == [set()]
    seen.clear()
    with bind_turn(GroupRun("42", 123, bot_id="1")):
        group = scripted_model([
            tool_call("deepseek_ocr", "blocked", file_path="/memory/group-123/SOUL.md"),
            tool_call("deepseek_ocr", "public", file_path="/memory/group-123/note.pdf"),
            answer("done"),
        ], observe=observe)
        result = await exercise(group, services, context=ctx, memory=group_memory)
    assert seen == [{"deepseek_ocr"}] * 3
    outputs = {m.tool_call_id: m for m in result["messages"] if m.role == "tool"}
    assert outputs["blocked"].status == "error"
    assert outputs["public"].status == "success"
    assert uploads == [(b"public", "note.pdf", "text_recognition")]

async def main():
    result = await invoke("查地震")
    assert calls == [TARGET]
    outputs = {message.tool_call_id: message for message in result["messages"] if message.role == "tool"}
    assert outputs["before"].status == "error"
    assert not any(DIRECT_TOOLS & visible for visible in visible_steps)
    assert outputs["read-skill"].status == "success"
    assert "earthquake-data" in outputs["after"].content
    next_turn = await invoke("聊点别的")
    next_outputs = {
        message.tool_call_id: message for message in next_turn["messages"] if message.role == "tool"
    }
    assert next_outputs["next-turn"].status == "error"
    assert calls == [TARGET]
    assert [m.name for m in result["messages"]
            if m.role == "tool" and m.status == "success" and m.name in {"read_file", TARGET}] == ["read_file", TARGET]
    await invoke("查雷达", [SKILL])
    await invoke("继续闲聊")
    assert [visible & declared for visible in visible_steps] == [
        set(), set(), manifests[SKILL], manifests[SKILL], set(), set(), manifests[SKILL], set(),
    ]
    await group_query_calls()
    await service_calls()

asyncio.run(main())
'''
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", script, str(Path(__file__).resolve().parents[2])],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
