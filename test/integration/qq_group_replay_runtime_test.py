"""Paired QQ replays through the real Harness, with an optional explicitly selected live model."""

# ruff: noqa: S101

import argparse
import asyncio
import json
import os
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[2]
CASES = [
    ("引用机器人的回复", "那周日呢？", True, "银杏", 1),
    ("无引用且意图明确", "按刚才的约定，周日乘哪趟车？", False, "云舟", 2),
    ("无引用且有歧义", "那周日呢？", False, "询问指雨衣还是车次", 2),
    ("独立新问题", "7 乘以 8 等于几？", False, "56", 2),
]


def _questions(parts):
    from pydantic_ai.messages import UserPromptPart

    rows = []
    for part in parts:
        if isinstance(part, UserPromptPart) and isinstance(part.content, str):
            try:
                row = json.loads(part.content)
            except ValueError:
                continue
            if isinstance(row, dict) and "question" in row:
                rows.append(row)
    return rows


async def replay(live):
    from core.adapters.milky.bindings import QqMessageAdapter
    from core.application.neutral_core import HyperBotCore
    from core.contracts import AgentRequest
    from core.contracts.sessions import QqSessionKey
    from core.infrastructure.database import MessageDatabase
    from core.runtime import cognitive
    from core.runtime.context_tokens import message_tokens
    from core.runtime.runtime_gateway import HyperBotRuntime
    from test.configuration import overrides
    from test.integration.scripted_model import answer, scripted_model

    captured = []

    def observe(names, parts):
        captured.append(_questions(parts))

    if not live:
        cognitive.create_agent_model = lambda **_: scripted_model([answer("offline")], observe=observe)
    overrides().SYSTEM_PROMPT = "你是测试群的助手。按群里约定的虚构事实回答。"
    from core.bootstrap.services import configure_milky
    configure_milky()
    db = MessageDatabase()
    adapter = QqMessageAdapter(99)

    class ReplayRuntime(HyperBotRuntime):
        async def prompt(self, request, **kwargs):
            return await super().prompt(replace(request, allow_local_tools=False, allow_native_web_search=False))

    core = HyperBotCore(ReplayRuntime())
    for seq, text in [(1, "出行约定，周六穿青雀雨衣，周日穿银杏雨衣。记住了吗？"),
                      (3, "车次约定，周六乘寒星号，周日乘云舟号。记住了吗？")]:
        speaker = 10 + seq
        key = QqSessionKey(99, 20, speaker)
        row = await db.insert(seq * 1000, seq, speaker, 20, "群成员", "user", text, bot_user_id=99)
        await db.qq_sessions.enqueue(key, row.message_id)
        await db.qq_sessions.start(key, row.message_id, row.time, {"message_id": str(seq), "content": text}, limit=10)
        await db.qq_sessions.begin_delivery(row.message_id)
        await db.insert(row.time + 100, seq + 1, 99, 20, "机器人", "assistant", "记好了。", bot_user_id=99,
                        session_trigger_id=row.message_id)

    for index, (name, text, quoted, expected, count) in enumerate(CASES):
        for offset, mode in enumerate(("personal", "shared")):
            seq = 100 + index * 2 + offset
            key = QqSessionKey(99, 20, seq)
            row = await db.insert(5000, seq, seq, 20, "丙", "user", text, bot_user_id=99)
            quote = {"message_id": "2", "content": "记好了。"} if quoted else None
            await db.qq_sessions.enqueue(key, row.message_id)
            context = await db.qq_sessions.start(key, row.message_id, row.time, {"message_id": str(seq), "quote": quote},
                                                 limit=10)
            # Every replay speaker is new to this group, so the personal baseline has no prior turns.
            history = tuple(context.history) if mode == "shared" else ()
            current = adapter.text_message(message_id=seq, group_id=20, user_id=seq, user_name="丙", text=text,
                                          created_at=datetime.fromtimestamp(5, UTC), quoted_payload=quote,
                                          metadata={"qq_trigger_id": row.message_id})
            request = AgentRequest(str(seq), current, history, "group-20", frozenset(), "qq")
            result = await core.run(request)
            assert result.status == "success", result.status
            if not live:
                selected = captured[-1]
                assert len(selected) == (count if mode == "shared" else 0)
                if quoted and selected:
                    assert "银杏" in selected[0]["question"]["content"]
            tokens = sum(message_tokens({"role": m.role, "content": m.content}) for m in history)
            print(json.dumps({"case": name, "mode": mode, "expected_shared": expected, "history_tokens_estimated": tokens,
                              "answer": result.text if live else None, "usage": dict(result.usage)}, ensure_ascii=False))
            await db.qq_sessions.silent(row.message_id)
    db.engine.dispose()


def test_offline_paired_group_replay(tmp_path):
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-X", "utf8", str(Path(__file__).resolve())],
        cwd=tmp_path, capture_output=True, encoding="utf-8", timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, help="Explicit v2 configuration to run eight live synthetic requests")
    config = parser.parse_args().config
    config = config.resolve(strict=True) if config else None
    sys.path.insert(0, str(ROOT))
    os.environ.update(PYTHON_DOTENV_DISABLED="1")
    os.environ.setdefault("NICKNAME", '["Test"]')
    previous = Path.cwd()
    with TemporaryDirectory(prefix="qq-group-eval-", ignore_cleanup_errors=True) as directory:
        os.chdir(directory)
        try:
            if not config:
                Path("env.toml").write_text('config_version=2\n[models]\nadvanced_model="gpt-4o"\n', encoding="utf-8")
            os.environ["HYPERBOT_CONFIG"] = str(config or Path("env.toml").resolve())
            asyncio.run(replay(bool(config)))
        finally:
            os.chdir(previous)
