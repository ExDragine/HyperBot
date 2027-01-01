# ruff: noqa: S101
import types
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest

from core.contracts.agent_context import AgentContext

_MEDIA_TOOLS = ["send_image", "send_audio", "send_voice", "send_video"]


@pytest.mark.asyncio
async def test_weekly_quota_reads_only_the_qq_sender(load_tool_module, monkeypatch):
    from pydantic_ai_harness.spend_limits import SpendEntry
    from sqlalchemy import create_engine

    from core.adapters.milky import quota as quota_module
    from core.capabilities.tool_registry import ToolFailure
    from core.contracts import ConversationRef
    from core.infrastructure import spend
    from core.infrastructure.weekly_budget import WeeklyBudget

    query = load_tool_module("adapter").get_weekly_quota
    engine = create_engine("sqlite://")
    monkeypatch.setattr(spend, "get_engine", lambda: engine)
    monkeypatch.setattr(quota_module, "weekly_limit", AsyncMock(return_value=10000))
    private = AgentContext("42", conversation=ConversationRef("qq", "1", "private", "42"))
    group = AgentContext("42", 123, conversation=ConversationRef("qq", "2", "group", "123"))
    other = AgentContext("43", 123, conversation=group.conversation)
    assert isinstance(await query(), ToolFailure)
    monkeypatch.setattr(quota_module, "QuotaAccount", WeeklyBudget)
    quota = WeeklyBudget("42", 10000)
    (status,) = await quota.limits.status(scope=quota._scope())
    store = spend.SqliteSpendStore(engine)
    await store.add_many([SpendEntry(key=status.key, usd=Decimal(2500))])
    report = await query(context=private)
    assert report == await query(context=group)
    assert "75%" in report and report.splitlines()[1] == "■" * 8 + "□" * 2
    full = await query(context=other)
    assert "100%" in full and full.splitlines()[1] == "■" * 10
    assert await quota.remaining() == 7500
    await store.add_many([SpendEntry(key=status.key, usd=Decimal(7499))])
    low = await query(context=group)
    assert "不足 0.1%" in low and low.splitlines()[1] == "■" + "□" * 9
    await store.add_many([SpendEntry(key=status.key, usd=Decimal(2))])
    report = await query(context=private)
    assert "剩余 0%" in report and report.splitlines()[1] == "□" * 10


@pytest.mark.asyncio
async def test_disabled_quota_skips_storage(load_tool_module, monkeypatch):
    from core.adapters.milky import quota as quota_module
    from core.contracts import ConversationRef
    from core.infrastructure import spend

    monkeypatch.setattr(quota_module, "weekly_limit", AsyncMock(return_value=0))
    monkeypatch.setattr(spend, "get_engine", lambda: pytest.fail("disabled quota accessed the database"))
    context = AgentContext("42", conversation=ConversationRef("qq", "1", "private", "42"))
    report = await load_tool_module("adapter").get_weekly_quota(context=context)
    assert "不限" in report and "%" not in report


@pytest.mark.asyncio
async def test_send_image_url(load_tool_module):
    adapter = load_tool_module("adapter")
    text, artifact = await adapter.send_image("https://example.com/a.png")
    assert text == "构建了一个图片消息，将在本轮结束后自动发送"
    assert artifact.kind == "image"
    assert artifact.name == "image.png"
    assert artifact.url == "https://example.com/a.png"


@pytest.mark.asyncio
async def test_send_image_local(load_tool_module, tmp_path):
    adapter = load_tool_module("adapter")
    media = tmp_path / "media.png"
    media.write_bytes(b"content")
    _, artifact = await adapter.send_image("/media.png", context=AgentContext(workspace_dir=str(tmp_path)))
    assert artifact.kind == "image"
    assert artifact.path == str(media)
    assert artifact.name == media.name
    assert artifact.url is None


@pytest.mark.asyncio
async def test_send_audio_url(load_tool_module):
    adapter = load_tool_module("adapter")
    text, artifact = await adapter.send_audio("https://example.com/a.mp3")
    assert text == "构建了一个音频消息，将在本轮结束后自动发送"
    assert artifact.kind == "audio"
    assert artifact.name == "audio.mp3"
    assert artifact.url == "https://example.com/a.mp3"


@pytest.mark.asyncio
async def test_send_audio_local(load_tool_module, tmp_path):
    adapter = load_tool_module("adapter")
    media = tmp_path / "media.mp3"
    media.write_bytes(b"content")
    _, artifact = await adapter.send_audio("/media.mp3", context=AgentContext(workspace_dir=str(tmp_path)))
    assert artifact.kind == "audio"
    assert artifact.path == str(media)
    assert artifact.name == media.name
    assert artifact.url is None


@pytest.mark.asyncio
async def test_send_voice_url(load_tool_module):
    adapter = load_tool_module("adapter")
    text, artifact = await adapter.send_voice("https://example.com/a.wav")
    assert text == "构建了一个语音消息，将在本轮结束后自动发送"
    assert artifact.kind == "audio"
    assert artifact.name == "voice.wav"
    assert artifact.url == "https://example.com/a.wav"


@pytest.mark.asyncio
async def test_send_voice_local(load_tool_module, tmp_path):
    adapter = load_tool_module("adapter")
    media = tmp_path / "media.wav"
    media.write_bytes(b"content")
    _, artifact = await adapter.send_voice("/media.wav", context=AgentContext(workspace_dir=str(tmp_path)))
    assert artifact.kind == "audio"
    assert artifact.path == str(media)
    assert artifact.name == media.name
    assert artifact.url is None


@pytest.mark.asyncio
async def test_send_video_url(load_tool_module):
    adapter = load_tool_module("adapter")
    text, artifact = await adapter.send_video("https://example.com/a.mp4")
    assert text == "构建了一个视频消息，将在本轮结束后自动发送"
    assert artifact.kind == "video"
    assert artifact.name == "video.mp4"
    assert artifact.url == "https://example.com/a.mp4"


@pytest.mark.asyncio
async def test_send_video_local(load_tool_module, tmp_path):
    adapter = load_tool_module("adapter")
    media = tmp_path / "media.mp4"
    media.write_bytes(b"content")
    _, artifact = await adapter.send_video("/media.mp4", context=AgentContext(workspace_dir=str(tmp_path)))
    assert artifact.kind == "video"
    assert artifact.path == str(media)
    assert artifact.name == media.name
    assert artifact.url is None


@pytest.mark.asyncio
async def test_send_emoji(load_tool_module):
    from core.capabilities.tool_registry import ToolFailure
    from core.contracts import AgentArtifact

    adapter = load_tool_module("adapter")
    text, artifact = await adapter.send_emoji("123")
    assert text == "构建了一个表情消息"
    assert artifact == AgentArtifact(kind="emoji", data=b"", mime_type="", emoji_id="123")

    failure, artifact = await adapter.send_emoji("  ")
    assert isinstance(failure, ToolFailure)
    assert artifact is None


@pytest.mark.asyncio
async def test_send_file_url(load_tool_module):
    adapter = load_tool_module("adapter")
    calls = []

    class DummyBot:
        async def upload_private_file(self, **kwargs):
            calls.append(kwargs)
            return "private-file-id"

    adapter.require_qq_bot = lambda context: DummyBot()

    result = await adapter.send_file(
        "https://example.com/report.pdf",
        context=AgentContext(user_id='456'),
    )

    assert result == "已发送私聊文件 report.pdf，file_id=private-file-id"
    assert calls == [
        {
            "user_id": 456,
            "url": "https://example.com/report.pdf",
            "file_name": "report.pdf",
        }
    ]


@pytest.mark.asyncio
async def test_send_file_local(load_tool_module, tmp_path):
    adapter = load_tool_module("adapter")
    local_file = tmp_path / "hello.txt"
    local_file.write_text("hello")
    calls = []

    class DummyBot:
        async def upload_private_file(self, **kwargs):
            calls.append(kwargs)
            return "private-file-id"

    adapter.require_qq_bot = lambda context: DummyBot()

    result = await adapter.send_file(
        "/hello.txt",
        context=AgentContext(user_id="456", workspace_dir=str(tmp_path)),
    )

    assert result == "已发送私聊文件 hello.txt，file_id=private-file-id"
    assert calls[0]["path"] == str(local_file)
    assert calls[0]["file_name"] == "hello.txt"


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", _MEDIA_TOOLS)
@pytest.mark.parametrize(
    "bad_source",
    [
        "not_a_url",
        "ftp://example.com/a.png",
        "//example.com/no-scheme",
        "\\\\example.com\\media.png",
        "https://[malformed-host",
        "data:image/png;base64,private-image-data",
        "bad\x00path",
        "",
    ],
)
async def test_invalid_media_source_returns_recoverable_result(load_tool_module, tool_name, bad_source):
    adapter = load_tool_module("adapter")
    text, artifact = await getattr(adapter, tool_name)(bad_source)

    assert artifact is None
    assert "媒体消息未加入回复" in text
    assert "无需再次发送" in text
    assert "private-image-data" not in text
    assert "malformed-host" not in text


@pytest.mark.asyncio
@pytest.mark.parametrize("source, valid", [
    ("https://example.com/media.png", True),
    ("https://[malformed-host", False),
    ("ftp://example.com/media.png", False),
    ("//example.com/media.png", False),
    ("\\\\example.com\\media.png", False),
])
async def test_remote_media_sources_do_not_probe_local_filesystem(load_tool_module, monkeypatch, source, valid):
    adapter = load_tool_module("adapter")

    def fail(*_args, **_kwargs):
        raise AssertionError("Remote sources must not be probed as local files")

    monkeypatch.setattr(adapter, "resolve_context_file", fail)

    _, artifact = await adapter.send_image(source)

    assert (artifact is not None) == valid


@pytest.mark.asyncio
async def test_send_at(load_tool_module):
    adapter = load_tool_module("adapter")
    calls = []

    class DummyBot:
        async def send_group_message(self, **kwargs):
            calls.append(kwargs)
            return types.SimpleNamespace(message_seq=9)

    adapter.require_qq_bot = lambda context: DummyBot()

    result = await adapter.send_at("12345", context=AgentContext(group_id=67890))

    assert result == "已在群 67890 @ 12345，message_seq=9"
    assert len(calls) == 1
    assert calls[0]["group_id"] == 67890
    assert calls[0]["message"][0].type == "mention"
    assert calls[0]["message"][0].data == {"user_id": 12345}


@pytest.mark.asyncio
async def test_send_at_all(load_tool_module):
    adapter = load_tool_module("adapter")
    calls = []

    class DummyBot:
        async def get_group_member_info(self, **kwargs):
            return {"role": "admin"}

        async def send_group_message(self, **kwargs):
            calls.append(kwargs)
            return types.SimpleNamespace(message_seq=11)

    adapter.require_qq_bot = lambda context: DummyBot()

    member = AgentContext(user_id="456", group_id=67890, group_member_role="member")
    assert "管理员" in await adapter.send_at_all(context=member)
    assert not calls
    admin = AgentContext(user_id="456", group_id=67890, group_member_role="admin")
    result = await adapter.send_at_all(context=admin)

    assert result == "已在群 67890 @全体成员，message_seq=11"
    assert len(calls) == 1
    assert calls[0]["group_id"] == 67890
    assert calls[0]["message"][0].type == "mention_all"


@pytest.mark.asyncio
async def test_injected_mention_sender_still_requires_live_admin_rights(load_tool_module):
    from unittest.mock import AsyncMock, create_autospec

    from core.contracts import ConversationRef
    from core.contracts.qq import QqServices

    adapter = load_tool_module("adapter")
    member = AsyncMock(side_effect=[{"role": "member"}, {"role": "admin"}])
    bot = types.SimpleNamespace(self_id="99", get_group_member_info=member)
    host = create_autospec(QqServices, instance=True, spec_set=True)
    host.get_bot.return_value = bot
    sender = host.send_mention
    sender.return_value = {"message_seq": 11}
    ctx = AgentContext("456", 123, "admin", conversation=ConversationRef("qq", "99", "group", "123"), qq_services=host)

    assert "管理员" in await adapter.send_at_all(group_id=124, context=ctx)
    member.assert_not_awaited()
    assert "管理员" in await adapter.send_at_all(context=ctx)
    member.assert_awaited_once_with(group_id=123, user_id=456, no_cache=True)
    sender.assert_not_awaited()
    assert await adapter.send_at_all(context=ctx) == "已在群 123 @全体成员，message_seq=11"
    assert member.await_count == 2
    sender.assert_awaited_once_with(bot, 123, user_id=None)


@pytest.mark.asyncio
async def test_send_text_with_at(load_tool_module):
    adapter = load_tool_module("adapter")
    calls = []

    class DummyBot:
        async def send_group_message(self, **kwargs):
            calls.append(kwargs)
            return types.SimpleNamespace(message_seq=10)

    adapter.require_qq_bot = lambda context: DummyBot()

    result = await adapter.send_text_with_at("12345", "你好", context=AgentContext(group_id=67890))

    assert result == "已在群 67890 @ 12345 并发送消息，message_seq=10"
    assert len(calls) == 1
    assert calls[0]["group_id"] == 67890
    assert [segment.type for segment in calls[0]["message"]] == ["mention", "text"]
    assert calls[0]["message"][0].data == {"user_id": 12345}
    assert calls[0]["message"][1].data == {"text": " 你好"}


def _ws_config(workspace_dir: str) -> AgentContext:
    return AgentContext(workspace_dir=workspace_dir)


@pytest.mark.asyncio
async def test_send_image_resolves_workspace_path(load_tool_module, tmp_path):
    adapter = load_tool_module("adapter")
    img = tmp_path / "photo.png"
    img.write_bytes(b"\x89PNG")

    _, artifact = await adapter.send_image("/photo.png", context=_ws_config(str(tmp_path)))

    assert artifact.kind == "image"
    assert artifact.path == str(img)


@pytest.mark.asyncio
async def test_send_file_resolves_workspace_path(load_tool_module, tmp_path):
    adapter = load_tool_module("adapter")
    f = tmp_path / "report.pdf"
    f.write_bytes(b"%PDF")
    calls = []

    class DummyBot:
        async def upload_group_file(self, **kwargs):
            calls.append(kwargs)
            return "group-file-id"

    adapter.require_qq_bot = lambda context: DummyBot()

    result = await adapter.send_file(
        "/report.pdf",
        "report.pdf",
        context=AgentContext(group_id=123, workspace_dir=str(tmp_path)),
    )

    assert result == "已发送群文件 report.pdf，file_id=group-file-id"
    assert calls == [
        {
            "group_id": 123,
            "path": str(f),
            "file_name": "report.pdf",
        }
    ]


@pytest.mark.asyncio
async def test_send_file_resolves_memory_virtual_path(load_tool_module, tmp_path):
    adapter = load_tool_module("adapter")
    workspace_dir = tmp_path / "workspaces" / "group-123"
    memory_dir = tmp_path / "memory" / "group-123"
    workspace_dir.mkdir(parents=True)
    memory_dir.mkdir(parents=True)
    attachment = memory_dir / "incoming.pdf"
    attachment.write_bytes(b"%PDF")
    calls = []

    class DummyBot:
        async def upload_group_file(self, **kwargs):
            calls.append(kwargs)
            return "memory-file-id"

    adapter.require_qq_bot = lambda context: DummyBot()
    result = await adapter.send_file(
        "/memory/group-123/incoming.pdf",
        context=AgentContext(group_id=123, virtual_roots={'/': str(workspace_dir), '/memory/group-123/': str(memory_dir)}),
    )

    assert result == "已发送群文件 incoming.pdf，file_id=memory-file-id"
    assert calls[0]["path"] == str(attachment)


@pytest.mark.asyncio
async def test_send_file_reports_platform_upload_failure(load_tool_module, tmp_path):
    adapter = load_tool_module("adapter")
    attachment = tmp_path / "report.pdf"
    attachment.write_bytes(b"%PDF")

    class DummyBot:
        async def upload_private_file(self, **_kwargs):
            raise RuntimeError("upload rejected")

    adapter.require_qq_bot = lambda context: DummyBot()
    result = await adapter.send_file(
        "/report.pdf",
        context=AgentContext(user_id="456", workspace_dir=str(tmp_path)),
    )

    assert result.startswith("文件发送失败：平台上传未成功")


@pytest.mark.asyncio
async def test_send_image_reports_missing_workspace_file_without_raising(load_tool_module):
    adapter = load_tool_module("adapter")

    text, artifact = await adapter.send_image("/nope.png", context=_ws_config("/nonexistent"))

    assert artifact is None
    assert "路径不存在" in text


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", _MEDIA_TOOLS)
@pytest.mark.parametrize("source", ["/photo.png", "photo.png", "/memory/group-123/photo.png"])
async def test_media_tools_resolve_current_virtual_mounts(load_tool_module, tmp_path, tool_name, source):
    adapter = load_tool_module("adapter")
    workspace = tmp_path / "workspace"
    memory = tmp_path / "memory"
    workspace.mkdir()
    memory.mkdir()
    (workspace / "photo.png").write_bytes(b"workspace media")
    (memory / "photo.png").write_bytes(b"memory media")
    config = AgentContext(workspace_dir=str(workspace), virtual_roots={'/': str(workspace), '/memory/group-123/': str(memory)})

    text, artifact = await getattr(adapter, tool_name)(source, context=config)

    expected_root = memory if source.startswith("/memory/") else workspace
    assert artifact.path == str(expected_root / "photo.png")
    assert artifact.url is None
    assert "将在本轮结束后自动发送" in text


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", _MEDIA_TOOLS)
@pytest.mark.parametrize("source", [
    "/../outside.png",
    "/memory/group-123/../outside.png",
    "/memory/group-other/photo.png",
    "/skills/photo.png",
])
async def test_media_tools_reject_traversal_and_unmounted_paths(load_tool_module, tmp_path, tool_name, source):
    adapter = load_tool_module("adapter")
    workspace = tmp_path / "workspace"
    memory = tmp_path / "memory" / "group-123"
    workspace.mkdir()
    memory.mkdir(parents=True)
    (tmp_path / "outside.png").write_bytes(b"private")
    (memory.parent / "outside.png").write_bytes(b"private")
    for relative in ("memory/group-other", "skills"):
        folder = workspace / relative
        folder.mkdir(parents=True)
        (folder / "photo.png").write_bytes(b"private")
    config = AgentContext(virtual_roots={'/': str(workspace), '/memory/group-123/': str(memory)})

    text, artifact = await getattr(adapter, tool_name)(source, context=config)

    assert artifact is None
    assert "挂载范围" in text
    assert source not in text


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", _MEDIA_TOOLS)
async def test_missing_mounts_do_not_fall_back_to_host_paths(load_tool_module, tmp_path, tool_name, monkeypatch):
    adapter = load_tool_module("adapter")
    local_file = tmp_path / "private.png"
    local_file.write_bytes(b"private")

    monkeypatch.chdir(tmp_path)
    send = getattr(adapter, tool_name)
    for source in (str(local_file), local_file.name):
        assert (await send(source)).artifact is None
        assert (await send(source, context=AgentContext())).artifact is None


@pytest.mark.asyncio
async def test_media_artifact_construction_errors_are_not_swallowed(load_tool_module, monkeypatch):
    adapter = load_tool_module("adapter")

    def fail(*_args, **_kwargs):
        raise ValueError("unexpected artifact construction failure")

    monkeypatch.setattr(adapter, "media_artifact", fail)

    with pytest.raises(ValueError, match="unexpected artifact construction failure"):
        await adapter.send_image("https://example.com/photo.png")
