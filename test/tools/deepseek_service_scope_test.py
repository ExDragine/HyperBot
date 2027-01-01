# ruff: noqa: S101
"""Service credentials and file bytes stay inaccessible outside the active QQ scope."""

import json
from dataclasses import replace

import pytest
from nonebot import get_driver
from pydantic_ai.workspaces import Workspace

from core.application.qq.group_turn import GroupRun
from core.application.qq.private_turn import SCHEDULED_SCOPES, PrivateChatRun, PrivateRun
from core.application.qq.qq_turn import bind_turn
from core.capabilities.tool_registry import ToolFailure
from core.contracts import ConversationRef, Participant
from core.contracts.agent_context import AgentContext
from core.providers.deepseek.tools import balance, ocr
from core.runtime.harness_workspace import HarnessWorkspace


@pytest.mark.asyncio
async def test_service_calls_recheck_identity_before_provider_access(monkeypatch, tmp_path):
    monkeypatch.setattr(get_driver().config, "superusers", {"42"})
    monkeypatch.setattr(balance, "get_provider_profile", lambda _: pytest.fail("read account credentials"))
    monkeypatch.setattr(ocr, "ocr_file", lambda *_a, **_kw: pytest.fail("uploaded a file"))
    memory = tmp_path / "group-123"
    memory.mkdir()
    (tmp_path / "file.pdf").write_bytes(b"data")
    workspace = Workspace(HarnessWorkspace(tmp_path, memory))
    private = AgentContext("42", workspace_dir=str(tmp_path), conversation=ConversationRef("qq", "1", "private", "42"))
    group = replace(private, group_id=123, conversation=ConversationRef("qq", "1", "group", "123"))
    for scope, context in [
        (None, private),
        (PrivateRun("42", scopes=SCHEDULED_SCOPES), private),
        (PrivateChatRun("42"), replace(private, conversation=None)),
        (PrivateChatRun("42"), replace(private, principal=Participant("7", "other"))),
        (PrivateChatRun("7"), private),
        (GroupRun("42", 123, bot_id="1", scheduled=True), group),
        (GroupRun("42", 123, bot_id="1", addressed=False), group),
        (GroupRun("42", 123, bot_id="2"), group),
        (GroupRun("42", 124, bot_id="1"), group),
    ]:
        with bind_turn(scope):
            assert isinstance(await balance.get_deepseek_api_balance(context=context), ToolFailure)
            denied = await ocr.deepseek_ocr("/file.pdf", context=context, workspace=workspace)
            assert isinstance(denied, ToolFailure) and "permission_denied" in denied
    with bind_turn(GroupRun("42", 123, bot_id="1")):
        assert isinstance(await balance.get_deepseek_api_balance(context=group), ToolFailure)
    with bind_turn(PrivateChatRun("42")):
        monkeypatch.setattr(get_driver().config, "superusers", set())
        assert isinstance(await balance.get_deepseek_api_balance(context=private), ToolFailure)


@pytest.mark.asyncio
async def test_manual_ocr_requires_both_context_and_workspace_path_access(monkeypatch, tmp_path):
    uploads = []

    async def upload(data, name, *, purpose):
        uploads.append((data, name, purpose))
        return {"pages": ["page"]}

    monkeypatch.setattr(ocr, "ocr_file", upload)
    root = tmp_path / "root"
    memory = tmp_path / "dm-7"
    root.mkdir()
    memory.mkdir()
    (root / "file.pdf").write_bytes(b"file")
    (memory / "revoked.pdf").write_bytes(b"revoked")
    workspace = Workspace(HarnessWorkspace(root, memory))
    context = AgentContext(
        "7", workspace_dir=str(root), conversation=ConversationRef("qq", "1", "private", "7"),
        virtual_roots={"/memory/dm-7/": str(memory)}, blocked_virtual_paths=("/memory/dm-7/revoked.pdf",),
    )
    with bind_turn(PrivateChatRun("7")):
        denied = await ocr.deepseek_ocr("/file.pdf", context=context)
        assert isinstance(denied, ToolFailure) and json.loads(denied)["code"] == "permission_denied"
        for path, code in (
            ("/memory/dm-7/revoked.pdf", "file_not_found"),
            ("/skills/qq-media/SKILL.md", "file_not_found"),
            ("/../root/file.pdf", "invalid_file_path"),
        ):
            denied = await ocr.deepseek_ocr(path, context=context, workspace=workspace)
            assert isinstance(denied, ToolFailure) and json.loads(denied)["code"] == code
        other = tmp_path / "other"
        other.mkdir()
        (other / "file.pdf").write_bytes(b"other")
        mismatched = Workspace(HarnessWorkspace(other, memory))
        denied = await ocr.deepseek_ocr("/file.pdf", context=context, workspace=mismatched)
        assert isinstance(denied, ToolFailure) and json.loads(denied)["code"] == "invalid_file_path"
        result = await ocr.deepseek_ocr("/file.pdf", context=context, workspace=workspace)
    assert not isinstance(result, ToolFailure)
    assert uploads == [(b"file", "file.pdf", "text_recognition")]
