# ruff: noqa: S101

from pathlib import Path
from unittest.mock import Mock, create_autospec

import pytest


def test_require_qq_bot_only_uses_bound_account(monkeypatch):
    import nonebot
    from nonebot.adapters.milky import Bot

    from core.application.qq import milky_tools
    from core.contracts.agent_context import AgentContext
    from core.contracts.models import ConversationRef

    bot = Mock(spec=Bot, self_id="99")
    lookup = Mock(return_value=bot)
    monkeypatch.setattr(nonebot, "get_bot", lookup)
    with pytest.raises(milky_tools.ToolInputError):
        milky_tools.require_qq_bot(AgentContext())
    lookup.assert_not_called()
    context = AgentContext(conversation=ConversationRef("qq", "99", "private", "123"))
    assert milky_tools.require_qq_bot(context) is bot
    lookup.assert_called_once_with("99")
    bot.self_id = "100"
    with pytest.raises(milky_tools.ToolInputError):
        milky_tools.require_qq_bot(context)
    lookup.return_value = Mock(self_id="99")
    with pytest.raises(milky_tools.ToolInputError):
        milky_tools.require_qq_bot(context)
    lookup.side_effect = KeyError("99")
    with pytest.raises(milky_tools.ToolInputError):
        milky_tools.require_qq_bot(context)


def test_injected_qq_services_recheck_account_without_falling_back(monkeypatch):
    from types import SimpleNamespace

    from core.application.qq import milky_tools
    from core.contracts import ConversationRef
    from core.contracts.agent_context import AgentContext
    from core.contracts.qq import QqServices

    monkeypatch.setattr(milky_tools, "default_qq_services", lambda: pytest.fail("unbound account lookup"))
    old = SimpleNamespace(self_id="99")
    new = SimpleNamespace(self_id=99)
    services = create_autospec(QqServices, instance=True, spec_set=True)
    lookup = services.get_bot
    lookup.side_effect = [old, new, SimpleNamespace(self_id="100"), KeyError("99")]
    chat = ConversationRef("qq", "99", "group", "7")
    ctx = AgentContext("42", 7, conversation=chat, qq_services=services)
    for other in (None, ConversationRef("other", "99", "group", "7")):
        with pytest.raises(milky_tools.ToolInputError, match="未绑定"):
            milky_tools.require_qq_bot(AgentContext("42", 7, conversation=other, qq_services=services))
    lookup.assert_not_called()
    assert milky_tools.require_qq_bot(ctx) is old
    assert milky_tools.require_qq_bot(ctx) is new
    with pytest.raises(milky_tools.ToolInputError, match="不匹配"):
        milky_tools.require_qq_bot(ctx)
    with pytest.raises(milky_tools.ToolInputError, match="未连接"):
        milky_tools.require_qq_bot(ctx)
    assert [call.args for call in lookup.call_args_list] == [("99",)] * 4


def test_resolve_local_path_resolves_against_root_dir(tmp_path):
    from core.application.qq.milky_tools import resolve_local_path

    (tmp_path / "report.pdf").write_text("pdf")

    result = resolve_local_path("/report.pdf", root_dir=str(tmp_path))
    assert result == (tmp_path / "report.pdf").resolve()


def test_resolve_local_path_resolves_relative_path(tmp_path, monkeypatch):
    from core.application.qq.milky_tools import resolve_local_path

    (tmp_path / "report.pdf").write_text("pdf")
    monkeypatch.chdir(tmp_path)

    result = resolve_local_path("report.pdf")
    assert result == (tmp_path / "report.pdf").resolve()


def test_resolve_local_path_returns_none_when_not_found(tmp_path):
    from core.application.qq.milky_tools import resolve_local_path

    assert resolve_local_path("/nope.txt", root_dir=str(tmp_path)) is None


def test_resolve_local_path_blocks_path_traversal(tmp_path):
    from core.application.qq.milky_tools import resolve_local_path

    root = tmp_path / "sandbox"
    root.mkdir()
    (root / "legal.txt").write_text("ok")
    (tmp_path / "secret.txt").write_text("secret")

    assert resolve_local_path("/legal.txt", root_dir=str(root)) is not None
    assert resolve_local_path("../secret.txt", root_dir=str(root)) is None
    assert resolve_local_path("../../etc/passwd", root_dir=str(root)) is None


def test_resolve_local_path_rejects_absolute_path_without_root_dir(tmp_path):
    from core.application.qq.milky_tools import resolve_local_path

    f = tmp_path / "real.txt"
    f.write_text("real")

    assert resolve_local_path(str(f)) is None


def test_resolve_local_path_root_dir_takes_priority_over_absolute_path(tmp_path):
    from core.application.qq.milky_tools import resolve_local_path

    real_file = tmp_path / "real.txt"
    real_file.write_text("real")

    sandbox = tmp_path / "shadow"
    sandbox.mkdir()

    result = resolve_local_path(str(real_file), root_dir=str(sandbox))
    assert result is None

    (sandbox / "real.txt").write_text("shadow")
    result = resolve_local_path("/real.txt", root_dir=str(sandbox))
    assert result == (sandbox / "real.txt").resolve()
    assert result is not None
    assert result.read_text() == "shadow"


def test_resolve_virtual_path_uses_longest_matching_mount(tmp_path):
    from core.application.qq.milky_tools import resolve_virtual_path

    workspace = tmp_path / "workspace"
    memory = tmp_path / "memory"
    workspace.mkdir()
    memory.mkdir()
    expected = memory / "attachment.txt"
    expected.write_text("memory")

    result = resolve_virtual_path(
        "/memory/group-1/attachment.txt",
        {"/": str(workspace), "/memory/group-1/": str(memory)},
    )

    assert result == expected.resolve()


def test_resolve_virtual_path_blocks_other_reserved_mounts_and_traversal(tmp_path):
    from core.application.qq.milky_tools import resolve_virtual_path

    workspace = tmp_path / "workspace"
    memory = tmp_path / "memory"
    workspace.mkdir()
    memory.mkdir()
    (tmp_path / "secret.txt").write_text("secret")

    roots = {"/": str(workspace), "/memory/group-1/": str(memory)}
    assert resolve_virtual_path("/memory/group-2/secret.txt", roots) is None
    assert resolve_virtual_path("/skills/secret.txt", roots) is None
    assert resolve_virtual_path("/../secret.txt", roots) is None


def test_binary_kwargs_from_uri_resolves_local_file(tmp_path, monkeypatch):
    from core.application.qq.milky_tools import binary_kwargs_from_uri

    (tmp_path / "a.txt").write_text("hello")
    monkeypatch.chdir(tmp_path)

    assert binary_kwargs_from_uri("a.txt") == {"path": str(Path("a.txt").resolve())}


def test_binary_kwargs_from_uri_resolves_from_root_dir(tmp_path):
    from core.application.qq.milky_tools import binary_kwargs_from_uri

    (tmp_path / "report.pdf").write_text("pdf")

    result = binary_kwargs_from_uri("/report.pdf", root_dir=str(tmp_path))
    assert result == {"path": str(tmp_path / "report.pdf")}


def test_binary_kwargs_from_uri_raises_for_unresolvable_path():
    from core.application.qq.milky_tools import binary_kwargs_from_uri

    with pytest.raises(ValueError, match="无效的文件 URI"):
        binary_kwargs_from_uri("/nope.pdf")


def test_binary_kwargs_from_uri_handles_http_url():
    from core.application.qq.milky_tools import binary_kwargs_from_uri

    result = binary_kwargs_from_uri("https://example.com/a.png")
    assert result == {"url": "https://example.com/a.png"}


def test_binary_kwargs_from_uri_handles_file_scheme(tmp_path):
    from core.application.qq.milky_tools import binary_kwargs_from_uri

    f = tmp_path / "data.bin"
    f.write_text("data")

    result = binary_kwargs_from_uri(f.as_uri())
    assert result == {"path": str(f)}


def test_binary_kwargs_from_uri_handles_base64():
    from core.application.qq.milky_tools import binary_kwargs_from_uri

    result = binary_kwargs_from_uri("base64://aGVsbG8=")
    assert result == {"base64": "aGVsbG8="}


def test_binary_kwargs_from_uri_returns_empty_for_none():
    from core.application.qq.milky_tools import binary_kwargs_from_uri

    assert binary_kwargs_from_uri(None) == {}
    assert binary_kwargs_from_uri("") == {}
    assert binary_kwargs_from_uri("  ") == {}
