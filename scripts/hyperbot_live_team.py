"""Opt-in live verification with synthetic data and simulated delivery."""

import asyncio
import json
import os
import sys
from contextlib import chdir
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "packages/hyperbot/src")]
TOPIC = (
    "核对3月流水，列明排除行号、应有余额、账面比应有多或少多少。"
    "同交易号只计一次，按入账日归月。期初1000，账面1260。"
    "A1 03-01 交易X 收入500，A2 03-01 交易X 收入500，A3 03-21 交易Y 支出220。"
    "B1 04-01 交易Z 对X的退款支出60。"
)


async def main(autonomous):
    import nonebot

    nonebot.init()
    with patch.object(nonebot, "require", lambda *_: None):
        from plugins.agent import handlers, private_tasks, private_team
    from utils.configs import EnvConfig
    from utils.delivery import DeliveryResult

    bot_id, user = "9217001", "9217002"
    a = private_tasks.identity(bot_id, user)
    async with private_tasks.task_store() as store:
        bot = private_team.PrivateTeam(a, store, lambda access, *_: access == a)
        roles = ("分析 去重并给出入账明细，提出跨月补查", "计算 计算余额与差异", "复核 独立核算")
        objective = TOPIC + "请在完成初步分析后，请另一位成员单独补查B1的归月，最终列出计算式。"
        if autonomous:
            roles = ("分析 识别并记录重复交易", "计算 核算期末余额和差异", "复核 独立核算")
            objective = TOPIC + "附注C1：业务员认为退款应当冲减原交易当月金额。"
        for role in roles:
            await bot.command("成员 样本 " + role)
        text = "/团队 协作 样本 " + objective
        event = SimpleNamespace(
            self_id=bot_id, data=SimpleNamespace(segments=[{"type": "text", "data": {"text": text}}])
        )
        context = handlers.AgentRequestContext(
            event=event,
            user_id=user,
            user_name="demo",
            event_id=1,
            group_id=None,
            msg_time=1000,
            text=text,
            quoted_images=[],
            images=[],
            videos=[],
        )
        sent = []
        run = {}

        async def send(group, reply, response):
            snapshot = (await bot.service.projects(a))["样本"]
            if snapshot["history"]:
                raise RuntimeError("saved before delivery")
            run.update(snapshot.get("cooperation", {}))
            sent.append(handlers.outgoing_message_content(response["messages"][-1]))
            return DeliveryResult(attempted=1, sent=1, errors=())

        with (
            patch.object(handlers, "send_messages", send),
            patch.object(handlers.storage, "messages_db", SimpleNamespace(insert=AsyncMock())),
        ):
            delivered = await handlers._run_qq_neutral(context, [])
        jobs = run.get("jobs", [])
        if not delivered or len(sent) != 1 or sent[0] != run.get("final"):
            raise RuntimeError(f"no delivered verdict after {run.get('calls')} calls, outputs={len(sent)}")
        answer = sent[0]
        saved = (await bot.service.projects(a))["样本"]
        checks = {
            "amounts": all(x in answer.replace(",", "") for x in ("1280", "20", "少")),
            "evidence": all(x in answer for x in ("A2", "B1")),
            "followup": any(j["source"] in run["workers"] and j["owner"] != j["source"] for j in jobs),
            "reviewed": jobs[-1]["owner"] == run["reviewer"],
            "confirmed": len(saved["history"]) == 1 and "cooperation" not in saved,
        }
        result = {
            "model": EnvConfig.ADVAN_MODEL,
            "objective": objective,
            "roles": roles,
            "entry": "QQ neutral / synthetic delivery",
            "calls": run["calls"],
            "checks": checks,
            "jobs": [{k: j[k] for k in ("owner", "text", "result", "source")} for j in jobs],
        }
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if not all(checks.values()):
            raise SystemExit("Failed acceptance checks")
        (ROOT / "outputs").mkdir(exist_ok=True)
        output = "hyperbot-autonomous-team.json" if autonomous else "hyperbot-live-team.json"
        (ROOT / "outputs" / output).write_text(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    if sys.argv[1:] not in (["--live"], ["--live", "--autonomous"]):
        raise SystemExit("Pass --live to use the configured provider with synthetic data.")
    os.environ["HYPERBOT_CONFIG"] = str(Path(os.getenv("HYPERBOT_CONFIG") or ROOT / "env.toml").resolve())
    os.environ["PYDANTIC_AI_NO_BANNER"] = "1"
    os.environ["NICKNAME"] = '["HyperBot"]'
    os.environ["PYDANTIC_AI_NO_VERSION_CHECK"] = "1"
    with TemporaryDirectory() as tmp, chdir(tmp):
        asyncio.run(main("--autonomous" in sys.argv))
