"""Host-side Milky and QQ plugin bindings for authorized ACP tool callbacks."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from nonebot.adapters.milky import Bot

    from core.contracts.qq import ScheduledTasks
    from core.infrastructure.database import Message


class MilkyServices:
    """Resolve host resources at call time so reconnects and role changes take effect."""

    def get_bot(self, account: str) -> Bot:
        from nonebot import get_bot
        from nonebot.adapters.milky import Bot

        from core.application.qq.milky_tools import ToolInputError

        bot = get_bot(account)
        if not isinstance(bot, Bot):
            raise ToolInputError("当前 QQ 机器人账号不匹配。")
        return bot

    def is_bot_owner(self, user_id: str) -> bool:
        from nonebot import get_driver
        from nonebot.adapters.milky import Adapter

        owners = get_driver().config.superusers
        prefix = Adapter.get_name().split(maxsplit=1)[0].lower()
        return user_id in owners or f"{prefix}:{user_id}" in owners

    def group_wake_word(self, group_id: int) -> str | None:
        from core.infrastructure.database import GroupSettingsManager, get_engine

        words = GroupSettingsManager(get_engine()).get(group_id, "wake_word")
        return words[0] if words else None

    async def search_messages(
        self, *, bot_user_id: int, group_id: int | None, user_id: int | None, **filters: Any,
    ) -> list[Message]:
        from core.adapters.milky.storage import get_database

        return await get_database().search_messages(
            bot_user_id=bot_user_id, group_id=group_id, user_id=user_id, **filters,
        )

    async def recalled_history(self, bot_id: int, group_id: int, sequences: list[int | None]) -> set[str]:
        from core.adapters.milky.storage import get_database

        return await get_database().qq_lifecycle.recalled(bot_id, group_id, sequences)

    async def weekly_quota_text(self, user_id: str) -> str:
        from core.adapters.milky.quota import weekly_quota_text

        return await weekly_quota_text(user_id)

    def task_manager(self) -> ScheduledTasks:
        from core.bootstrap.services import task_manager

        return task_manager()

    async def recalled_attachment_paths(self, bot_id: int, group_id: int) -> list[str]:
        from core.infrastructure.database import get_engine
        from core.infrastructure.database.qq_lifecycle import QqLifecycleStore

        return await QqLifecycleStore(get_engine()).recalled_attachment_paths(bot_id, group_id)

    async def message_recalled(self, bot_id: int, group_id: int, message_seq: int) -> bool:
        from core.infrastructure.database import get_engine
        from core.infrastructure.database.qq_lifecycle import QqLifecycleStore

        return bool(await QqLifecycleStore(get_engine()).recalled(bot_id, group_id, [message_seq]))

    async def load_attachments(
        self, bot: Bot, scene: str, peer_id: int, message_seq: int, *,
        workspace_key: str, memory_dir: str, attachment_index: int | None,
    ) -> dict:
        from core.adapters.milky.historical_attachments import load_historical_attachments
        from core.adapters.milky.reply_context import MessageSource
        from core.adapters.milky.storage import get_database

        return await load_historical_attachments(
            bot, MessageSource(str(bot.self_id), scene, peer_id), message_seq, get_database(),
            workspace_key=workspace_key, memory_dir=memory_dir, attachment_index=attachment_index,
        )

    async def send_mention(
        self, bot: Bot, group_id: int, *, user_id: int | None, text: str | None = None,
    ) -> object:
        from nonebot.adapters.milky.message import MessageSegment

        message = [MessageSegment.mention_all() if user_id is None else MessageSegment.mention(user_id)]
        if text is not None:
            message.append(MessageSegment.text(f" {text}"))
        return await bot.send_group_message(group_id=group_id, message=message)


milky_services = MilkyServices()
