# ruff: noqa: S101

import pytest

from core.application.qq.milky_tools import ToolInputError
from core.application.qq.platform_authorization import require_bot_owner
from core.contracts.agent_context import AgentContext


@pytest.mark.parametrize("owner", ["123", "milky:123"])
def test_only_owner_identity_is_authorized(monkeypatch, owner):
    from nonebot import get_driver

    monkeypatch.setattr(get_driver().config, "superusers", {owner})
    context = AgentContext(user_id="456", group_id=None, group_member_role=None, workspace_dir=".")
    with pytest.raises(ToolInputError):
        require_bot_owner(context)
    require_bot_owner(AgentContext(user_id='123'))


def test_owner_check_uses_current_host_and_rejects_other_platforms(monkeypatch):
    from unittest.mock import create_autospec

    from core.application.qq import qq_services
    from core.contracts import ConversationRef

    monkeypatch.setattr(qq_services, "default_qq_services", lambda: pytest.fail("unexpected fallback"))
    services = create_autospec(qq_services.QqServices, instance=True, spec_set=True)
    check = services.is_bot_owner
    check.side_effect = [True, False]
    other = ConversationRef("other", "7", "private", "123")
    with pytest.raises(ToolInputError):
        require_bot_owner(AgentContext("123", conversation=other, qq_services=services))
    check.assert_not_called()
    chat = ConversationRef("qq", "7", "private", "123")
    context = AgentContext("123", conversation=chat, qq_services=services)
    require_bot_owner(context)
    with pytest.raises(ToolInputError, match="超级用户"):
        require_bot_owner(context)
    assert [call.args for call in check.call_args_list] == [("123",), ("123",)]


@pytest.mark.asyncio
@pytest.mark.parametrize("module, name, args", [
    ("milky_friend", "accept_friend_request", {"initiator_uid": "u-456"}),
    ("milky_friend", "reject_friend_request", {"initiator_uid": "u-456"}),
    ("milky_friend", "delete_friend", {"user_id": 456}),
    ("milky_group", "accept_group_invitation", {"group_id": 123, "invitation_seq": 77}),
    ("milky_group", "reject_group_invitation", {"group_id": 123, "invitation_seq": 77}),
])
async def test_normal_users_cannot_manage_bot_relationships(load_tool_module, monkeypatch, module, name, args):
    tool_module = load_tool_module(module)
    monkeypatch.setattr(tool_module, "require_qq_bot", lambda _: pytest.fail("unauthorized tool accessed bot"))
    result = await getattr(tool_module, name)(**args, context=AgentContext(user_id='not-owner'))
    assert "超级用户" in result
