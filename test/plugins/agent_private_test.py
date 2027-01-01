"""QQ foreground and scheduled private chat through real Harness with an offline model."""
# ruff: noqa: S101

import re
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from nonebot.adapters.milky.event import FriendMessageEvent
from nonebot.adapters.milky.model.message import IncomingMessage

from core.application.qq.private_turn import private_run
from core.contracts import AgentArtifact, AgentResponse
from core.contracts.delivery import DeliveryResult
from test.configuration import overrides

pytestmark = pytest.mark.asyncio


@pytest.fixture
def qq_base(monkeypatch):
    from plugins.agent import handlers

    state = SimpleNamespace(sent=[], saved=[], calls=[], response=AgentResponse(text="ok"), success=True)

    class Core:
        async def run(self, request, *, tools, progress_reporter=None):
            assert progress_reporter is None
            state.calls.append(private_run.get())
            return state.response

    async def send(group, reply, response):
        body = handlers.outgoing_message_content(response["messages"][-1])
        state.sent.append(body)
        return DeliveryResult(attempted=1, sent=int(state.success), errors=() if state.success else ("failed",))

    async def insert(**kwargs):
        state.saved.append(kwargs["content"])

    async def run(text, *, segments=None):
        if segments is None:
            segments = [{"type": "text", "data": {"text": text}}]
        incoming = IncomingMessage(
            message_scene="friend", peer_id=7, sender_id=7, message_seq=len(state.sent) + 1,
            time=1, segments=segments,
        )
        event = FriendMessageEvent.model_validate({"self_id": 42, "time": 1, "to_me": True, "data": incoming})
        context = handlers.AgentRequestContext(
            event=event,
            user_id=event.get_user_id(),
            user_name="u",
            event_id=event.data.message_seq,
            group_id=None,
            msg_time=1000,
            text=text,
            quoted_images=[],
            images=[],
            videos=[],
        )
        result = await handlers._run_qq_neutral(context, [])
        assert private_run.get() is None
        return result

    monkeypatch.setattr(handlers, "HyperBotCore", lambda *_: Core())
    monkeypatch.setattr(handlers, "send_messages", send)
    monkeypatch.setattr(handlers.storage, "messages_db", SimpleNamespace(insert=insert))
    state.run = run
    return state


@pytest.fixture
def chat_runtime(qq_base, monkeypatch, offline_agent_eval, scripted_acp):
    from core.application.neutral_core import HyperBotCore
    from core.capabilities.tool_registry import tool
    from core.runtime import cognitive
    from plugins.agent import handlers
    from plugins.clockwork import agent_task_handler
    from test.integration.scripted_model import scripted_model

    monkeypatch.setattr(agent_task_handler, "AcpRuntime", lambda: scripted_acp)
    reads = []

    @tool
    async def deepseek_web_search(query: str) -> str:
        """Look up a synthetic price page."""
        reads.append(query)
        return "订阅和 API 计费方式不同。"

    def install(replies, observe):
        model = scripted_model(replies, observe=observe)
        monkeypatch.setattr(cognitive, "create_agent_model", lambda **_: model)
        monkeypatch.setattr(handlers, "prompt_runtime", scripted_acp)
        return reads

    monkeypatch.setattr("core.runtime.entry_policy.catalog_model_profile", lambda *_: {"max_input_tokens": 128000})
    monkeypatch.setattr(cognitive, "agent_tools", SimpleNamespace(
        direct_tools=[deepseek_web_search], skill_tools=[], restricted_tools=[],
        is_read_only_tool=lambda item: item is deepseek_web_search,
    ))
    monkeypatch.setattr(cognitive, "detect_browser_capture_intent", AsyncMock(return_value=set()))
    monkeypatch.setattr(cognitive, "build_document_spec", lambda: None)
    monkeypatch.setattr(handlers, "HyperBotCore", HyperBotCore)
    return install


def _ask_format():
    from test.integration.scripted_model import answer

    question = {"header": "格式", "question": "需要哪种格式？", "options": [{"label": "PDF"}, {"label": "DOCX"}]}
    return answer(tool_calls=[{"name": "ask_user_question", "id": "format", "args": {"questions": [question]}}])


def _continuation(question):
    match = re.search(r"继续任务 [a-f0-9]+", question)
    assert match is not None
    return match[0]


async def test_private_task_controls_work_without_model_or_tools(qq_base, chat_runtime, monkeypatch):
    from core.runtime import cognitive

    chat_runtime([_ask_format()], lambda *_: None)
    assert await qq_base.run("生成报告")
    question = qq_base.sent[-1]
    command = _continuation(question)
    model = Mock(side_effect=RuntimeError("model offline"))
    capture = AsyncMock(side_effect=RuntimeError("decision offline"))
    mcp = AsyncMock(side_effect=RuntimeError("MCP offline"))
    monkeypatch.setattr(cognitive, "create_agent_model", model)
    monkeypatch.setattr(cognitive, "detect_browser_capture_intent", capture)
    monkeypatch.setattr(cognitive.agent_tools, "native_toolsets", mcp, raising=False)
    assert await qq_base.run(command) and qq_base.sent[-1] == question
    assert await qq_base.run("继续任务 bad PDF") and "编号" in qq_base.sent[-1]
    assert await qq_base.run("取消继续") and "清除" in qq_base.sent[-1]
    assert await qq_base.run(f"{command} PDF") and "没有" in qq_base.sent[-1]
    assert await qq_base.run("恢复任务") and "没有" in qq_base.sent[-1]
    model.assert_not_called()
    capture.assert_not_awaited()
    mcp.assert_not_awaited()


async def test_failed_question_delivery_can_be_retrieved_without_answering(qq_base, chat_runtime):
    from test.integration.scripted_model import answer

    calls = []
    chat_runtime([_ask_format(), answer("已选择 PDF")], lambda names, parts: calls.append(parts))
    qq_base.success = False
    assert not await qq_base.run("生成报告")
    question = qq_base.sent[-1]
    assert not qq_base.saved
    qq_base.success = True
    assert await qq_base.run("继续任务") and qq_base.saved == [question]
    assert await qq_base.run("继续任务 PDF") and "编号" in qq_base.saved[-1]
    assert len(calls) == 1
    assert await qq_base.run(f"{_continuation(question)} PDF")
    assert qq_base.saved[-1] == "已选择 PDF" and len(calls) == 2
    assert await qq_base.run("继续任务") and "没有" in qq_base.saved[-1]


async def test_private_answer_consumed_only_when_dispatch_starts(qq_base, chat_runtime, monkeypatch):
    from core.runtime import cognitive

    def interrupt(*_):
        raise RuntimeError("model interrupted")

    calls = []
    chat_runtime([_ask_format(), interrupt], lambda names, parts: calls.append(parts))
    assert await qq_base.run("生成报告")
    question = qq_base.sent[-1]
    command = _continuation(question)
    with monkeypatch.context() as setup:
        mcp = AsyncMock(side_effect=RuntimeError("MCP offline"))
        setup.setattr(cognitive.agent_tools, "native_toolsets", mcp, raising=False)
        await qq_base.run(f"{command} PDF")
        mcp.assert_awaited_once()
        assert len(calls) == 1
    assert await qq_base.run(command) and qq_base.sent[-1] == question
    await qq_base.run(f"{command} PDF")
    assert len(calls) == 2 and "PDF" in str(calls[-1])
    assert await qq_base.run(f"{command} PDF") and "没有" in qq_base.sent[-1]
    assert len(calls) == 2


async def test_recovery_is_tool_free_until_text_delivery_is_confirmed(qq_base, chat_runtime, monkeypatch):
    from core.runtime import cognitive
    from test.integration.scripted_model import answer

    def interrupt(*_):
        raise RuntimeError("simulated interruption")

    observed = []
    reads = chat_runtime([
        answer(tool_calls=[{"name": "load_capability", "id": "load", "args": {"id": "weather-hazards"}}]),
        answer(tool_calls=[{"name": "deepseek_web_search", "id": "lookup", "args": {"query": "订阅"}}]),
        interrupt, answer("第一次总结"), answer("第二次总结"),
    ], lambda names, parts: observed.append((names, parts)))
    await qq_base.run("查一下订阅")
    assert reads == ["订阅"]
    mcp = AsyncMock(side_effect=RuntimeError("MCP offline"))
    hosted = Mock(side_effect=RuntimeError("hosted tools offline"))
    capture = AsyncMock(side_effect=RuntimeError("decision offline"))
    monkeypatch.setattr(cognitive.agent_tools, "native_toolsets", mcp, raising=False)
    monkeypatch.setattr(cognitive, "provider_hosted_tools_middleware", hosted)
    monkeypatch.setattr(cognitive, "detect_browser_capture_intent", capture)
    qq_base.success = False
    assert not await qq_base.run("恢复任务")
    assert qq_base.sent[-1] == "第一次总结" and "第一次总结" not in qq_base.saved
    qq_base.success = True
    assert await qq_base.run("恢复任务") and qq_base.saved[-1] == "第二次总结"
    assert await qq_base.run("恢复任务") and "没有" in qq_base.sent[-1]
    assert len(observed) == 5 and reads == ["订阅"]
    assert "气象观测与地震" in str(observed[1][1])
    for names, parts in observed[3:]:
        assert not names and "订阅和 API 计费方式不同" in str(parts)
        assert "气象观测与地震" not in str(parts)
    mcp.assert_not_awaited()
    hosted.assert_not_called()
    capture.assert_not_awaited()


async def test_private_question_requires_an_answer_from_the_sender(qq_base, chat_runtime):
    from core.adapters.milky.message_normalizer import normalize_segments
    from test.integration.scripted_model import answer, pai

    calls = []
    chat_runtime([_ask_format(), answer("已选择 PDF")], lambda names, parts: calls.append(parts))
    assert await qq_base.run("生成报告")
    question = qq_base.sent[-1]
    command = _continuation(question)

    # A file description is available to the chat model, but cannot answer a deferred question.
    segments = [
        {"type": "text", "data": {"text": command}},
        {"type": "file", "data": {"file_name": "DOCX", "file_size": 42}},
    ]
    normalized = await normalize_segments(None, segments)
    assert "DOCX" in normalized.content
    assert await qq_base.run(normalized.content, segments=segments)
    assert len(calls) == 1 and qq_base.sent[-1] == question

    segments = [
        {"type": "reply", "data": {"message_seq": 1}},
        {"type": "markdown", "data": {"content": f"{command} PDF"}},
    ]
    assert await qq_base.run(f"{command} PDF", segments=segments)
    assert len(calls) == 2 and qq_base.sent[-1] == "已选择 PDF"
    result = next(p for p in calls[-1] if isinstance(p, pai.ToolReturnPart) and p.tool_call_id == "format")
    assert "PDF" in str(result.content) and "DOCX" not in str(result.content)


@pytest.mark.parametrize("first_load", ["load_capability", "read_file"])
async def test_answering_a_private_question_requires_fresh_skill_load(qq_base, chat_runtime, first_load):
    from core.capabilities.tool_registry import tool
    from core.runtime import cognitive
    from test.integration.scripted_model import answer

    executed = []

    @tool
    async def get_china_earthquake(tool_call_id: str) -> str:
        """Return a synthetic record."""
        executed.append(tool_call_id)
        return "offline"

    cognitive.agent_tools.skill_tools.append(get_china_earthquake)
    visible = []
    load = {"name": "load_capability", "args": {"id": "weather-hazards"}, "id": "load"}
    read = {"name": "read_file", "args": {"path": "/skills/weather-hazards/SKILL.md"}, "id": "read"}
    lookup = {"name": "get_china_earthquake", "args": {}, "id": "before-load"}
    chat_runtime([
        answer(tool_calls=[read if first_load == "read_file" else load]), _ask_format(),
        answer(tool_calls=[lookup]), answer(tool_calls=[dict(load, id="reload")]),
        answer(tool_calls=[dict(lookup, id="after-load")]), answer("完成"),
    ], lambda names, parts: visible.append("get_china_earthquake" in names))
    assert await qq_base.run("整理地震记录")
    assert visible == [False, True]
    assert await qq_base.run(f"{_continuation(qq_base.sent[-1])} PDF")
    assert visible[2:] == [False, False, True, True]
    assert executed == ["after-load"]
    assert qq_base.sent[-1] == "完成"


async def test_private_search_runs_once_without_review(qq_base, chat_runtime, monkeypatch, tmp_path):
    from core.decision.decision_llm import DecisionLLM
    from test.integration.scripted_model import answer

    qq = qq_base
    review = AsyncMock(side_effect=TimeoutError)
    monkeypatch.setattr(DecisionLLM, "structured", review)
    calls = []
    reply = "订阅和 API 计费方式不同。"
    reads = chat_runtime([
        answer(tool_calls=[{"name": "deepseek_web_search", "id": "lookup", "args": {"query": "订阅"}}]),
        answer(reply),
    ], lambda names, parts: calls.append(names))

    assert await qq.run("查一下订阅和 API 分别怎么收费")
    assert reads == ["订阅"] and len(calls) == 2
    assert "write_plan" in calls[0] and "read_file" in calls[0]
    assert qq.sent == qq.saved == [reply]
    review.assert_not_awaited()
    assert {"tasks.sqlite", "supervisor.sqlite"}.isdisjoint(p.name for p in tmp_path.rglob("*.sqlite"))


@pytest.mark.parametrize("judge_failure", ["timeout", "unconfigured"])
async def test_judge_failure_blocks_writes_but_allows_chat(qq_base, chat_runtime, monkeypatch, judge_failure):
    from core.capabilities.tool_registry import tool
    from core.runtime import cognitive, harness_controls
    from test.integration.scripted_model import answer, scripted_model

    writes, judgments = [], []

    @tool
    async def set_nickname(nickname: str) -> str:
        """Change the bot nickname."""
        writes.append(nickname)
        return "done"

    def timeout(*args):
        judgments.append(True)
        raise TimeoutError

    cognitive.agent_tools.direct_tools.append(set_nickname)
    if judge_failure == "timeout":
        monkeypatch.setattr(harness_controls, "decision_model", lambda: scripted_model([timeout]))
    else:
        monkeypatch.setattr(harness_controls, "decision_model", Mock(side_effect=ValueError("unconfigured")))

    chat_runtime([answer("你好")], None)
    assert await qq_base.run("你好")
    assert not judgments
    chat_runtime([
        answer(tool_calls=[{"name": "set_nickname", "id": "edit", "args": {"nickname": "test"}}]),
        answer("未更改昵称"),
    ], None)
    assert await qq_base.run("修改昵称")
    assert judgments == ([True] if judge_failure == "timeout" else [])
    assert not writes
    assert qq_base.sent == qq_base.saved == ["你好", "未更改昵称"]


async def test_retired_commands_are_not_tool_prompts(qq_base):
    for command in ("/ATLAS 继续 abc", "/回答 abc 批准", "/目标 新建 任务", "/电脑 执行", "/学习", "/群助手 执行 清理"):
        assert await qq_base.run(command)
        assert "下线" in qq_base.sent[-1]
    assert not qq_base.calls


async def test_only_delivered_replies_enter_history(qq_base):
    assert await qq_base.run("帮我分析一下")
    assert len(qq_base.calls) == 1
    before = len(qq_base.saved)
    qq_base.success = False
    assert not await qq_base.run("再试一次")
    assert len(qq_base.saved) == before


async def test_changed_artifact_is_rejected(qq_base, monkeypatch):
    from core.application.qq.qq_conversation import QqConversation

    qq_base.response = AgentResponse(text="42", artifacts=(AgentArtifact("image", b"first", "image/png"),))
    send = QqConversation.send

    async def swap(self, target, response):
        changed = replace(response, artifacts=(replace(response.artifacts[0], data=b"second"),))
        return await send(self, target, changed)

    monkeypatch.setattr(QqConversation, "send", swap)
    assert not await qq_base.run("请标注来源")
    assert not qq_base.saved and not qq_base.sent


async def test_closed_turn_cannot_send_after_waiting_for_delivery(qq_base, monkeypatch):
    from core.application.qq.qq_conversation import QqConversation

    deliver = QqConversation._deliver

    async def close_before_delivery(self, target, response):
        await self.close()
        return await deliver(self, target, response)

    monkeypatch.setattr(QqConversation, "_deliver", close_before_delivery)
    assert not await qq_base.run("稍后发送")
    assert not qq_base.saved and not qq_base.sent


async def test_private_clockwork_runs_directly(monkeypatch, chat_runtime):
    from dataclasses import replace

    from core.adapters.milky import private_account
    from core.capabilities.tool_registry import tool
    from core.runtime import cognitive
    from plugins.clockwork import agent_task_handler as handler
    from test.integration.scripted_model import answer

    bots = {"42": SimpleNamespace(self_id="42")}
    monkeypatch.setattr(handler, "resolve_qq_bot", bots.__getitem__)
    from core.bridge.operations import run_operation

    async def operation(method, **params):
        return await run_operation(method, params)

    monkeypatch.setattr(handler.worker, "operation", operation)
    monkeypatch.setattr(private_account, "get_bots", lambda: bots)
    monkeypatch.setattr(overrides(), "AGENT_MODULE_ENABLED", True)
    metadata = handler.ScheduledJob(
        archived=False, target_type="user", target_id="7", owner_user_id="7", delivery_mode="final", prompt="今日天气",
    )
    manager = SimpleNamespace(begin_agent_delivery=AsyncMock())
    send = AsyncMock()
    monkeypatch.setattr(handler, "_send_final_text", send)

    @tool
    async def set_nickname(nickname: str) -> str:
        """A platform write outside the scheduled grant."""
        pytest.fail("unexpected platform write")

    def observe(names, parts):
        scope = private_run.get()
        assert scope is not None
        assert scope.user_id == "7" and scope.scopes == {"skills", "web", "media"}
        assert "deepseek_web_search" in names
        assert not {
            "set_nickname", "read_file", "write_memory", "delegate_task", "ask_user_question",
            "read_plan", "write_plan", "add_task",
        }.intersection(names)

    cognitive.agent_tools.direct_tools.append(set_nickname)
    chat_runtime([answer("晴")], observe)
    claim = "ok"
    result = await handler.run_agent_task("job", manager=manager, metadata=metadata, bot_user_id="42", claim_token=claim)
    assert private_run.get() is None
    assert result.messages_sent == 1 and result.output_summary == "晴"
    manager.begin_agent_delivery.assert_awaited_once_with("job", "ok", "user", "7")
    send.assert_awaited_once()
    with pytest.raises(PermissionError):
        await handler.run_agent_task("job", manager=manager, metadata=metadata, bot_user_id="42")
    metadata = replace(metadata, prompt="token=synthetic-secret")
    with pytest.raises(PermissionError):
        await handler.run_agent_task("job", manager=manager, metadata=metadata, bot_user_id="42", claim_token=claim)
    send.assert_awaited_once()


@pytest.mark.parametrize(("target_type", "target_id", "delivery_mode"), [
    ("group", "100", "final"), ("group", "100", "none"),
    ("user", "7", "none"), ("user", "8", "final"),
])
async def test_clockwork_targets_use_restricted_tools_even_inside_a_live_turn(
    monkeypatch, chat_runtime, target_type, target_id, delivery_mode,
):
    from core.application.qq.group_turn import group_run
    from core.application.qq.private_turn import PrivateChatRun
    from core.application.qq.qq_turn import bind_turn, current_turn
    from core.capabilities.tool_registry import tool
    from core.runtime import cognitive
    from plugins.clockwork import agent_task_handler as handler
    from test.integration.scripted_model import answer

    @tool
    async def send_group_message(text: str) -> str:
        """A direct send must not be offered to a scheduled job."""
        pytest.fail("unexpected direct delivery")

    @tool
    async def search_messages(query: str) -> str:
        """Do not expose QQ history to the scheduled model."""
        pytest.fail("unexpected history access")

    @tool
    async def get_paint(prompt: str) -> str:
        """Generate a synthetic image."""
        return "picture"

    cognitive.agent_tools.direct_tools.extend([send_group_message, search_messages, get_paint])
    mcp = AsyncMock(return_value=[])
    monkeypatch.setattr(cognitive.agent_tools, "native_toolsets", mcp, raising=False)
    document = Mock(side_effect=AssertionError("unexpected document initialization"))
    monkeypatch.setattr(cognitive, "build_document_spec", document)
    monkeypatch.setattr(handler, "resolve_qq_bot", lambda _: SimpleNamespace(self_id="42"))
    send = AsyncMock()
    monkeypatch.setattr(handler, "_send_final_text", send)
    manager = SimpleNamespace(begin_agent_delivery=AsyncMock())
    metadata = handler.ScheduledJob(
        archived=False, target_type=target_type, target_id=target_id, owner_user_id="7",
        delivery_mode=delivery_mode, prompt="今日天气",
    )
    seen = []

    def observe(names, parts):
        scope = current_turn("7", 100 if target_type == "group" else None)
        assert scope.scopes == {"skills", "web", "media"}
        assert {"deepseek_web_search", "get_paint"} <= names
        assert not names.intersection({
            "search_messages", "send_group_message", "send_plain_text", "read_file",
            "write_file", "read_memory", "write_memory", "delegate_task", "ask_user_question",
            "read_plan", "write_plan", "add_task",
        })
        assert "本轮为群聊问答" not in str(parts)
        seen.append(scope)

    chat_runtime([answer("晴")], observe)
    claim = "scheduled-claim"
    outer = PrivateChatRun("7")
    with bind_turn(outer):
        result = await handler.run_agent_task(
            "job", manager=manager, metadata=metadata, bot_user_id="42", claim_token=claim,
        )
        assert private_run.get() is outer and group_run.get() is None
    assert len(seen) == 1 and seen[0] is not outer
    assert result.output_summary == "晴"
    assert send.await_count == manager.begin_agent_delivery.await_count == int(delivery_mode == "final")
    mcp.assert_not_awaited()
    document.assert_not_called()


async def test_scheduled_profile_rejects_missing_or_foreground_grant():
    from core.application.qq.private_turn import PrivateChatRun
    from core.application.qq.qq_turn import bind_turn, scope_for_profile

    for turn in (None, PrivateChatRun("7")):
        with bind_turn(turn), pytest.raises(PermissionError):
            scope_for_profile("scheduled-task", "7", None)
