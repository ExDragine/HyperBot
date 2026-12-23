"""Private learning accepts only text authored in the current QQ event."""

import asyncio
import re

from hyperbot import ContinuousLearning
from hyperbot.adapters.pydantic_ai import Extraction, instructions
from hyperbot.core import canonical
from hyperbot.learning.memory import parse_instruction
from nonebot import logger
from pydantic_ai_harness import ArtifactScanner

from utils.decision_llm import DecisionLLM
from utils.message import sanitize_outgoing_text

# Ordinary chat also passes this filter. Only turn on injection checks for learning material.
CREDENTIAL_PATTERNS = {
    "private_credentials": r"sk-[\w-]{16,}|(?:password|api[_-]?key|token|密码|验证码|密钥)\s*[:=： ]|Bearer\s+\S+",
}
_CREDENTIALS = ArtifactScanner(threats=(), extra_patterns=CREDENTIAL_PATTERNS)
_LEARNING = ArtifactScanner(extra_patterns=CREDENTIAL_PATTERNS)


def sensitive(text: str) -> bool:
    return _CREDENTIALS.scan(text).flagged


def safe_feedback(text: str) -> bool:
    return not _LEARNING.scan(text).flagged


def authored_text(event) -> str:
    # Never interpret OCR, quoted/forwarded messages or platform card labels as consent.
    segments = getattr(getattr(event, "data", None), "segments", ())
    if not segments or any(part.get("type") != "text" for part in segments):
        return ""
    text = "".join(part.get("data", {}).get("text", "") for part in segments).strip()
    return text if len(text) <= 4096 and not sensitive(text) else ""


async def extract(packet):
    result = await DecisionLLM(max_retries=0, timeout=8).structured(
        instructions("extractor") + " 仅提取明确的非敏感表达偏好。排除账号、身份、密钥、链接、转述与单次要求。",
        canonical(packet),
        Extraction,
    )
    return [item for item in result.signals if not _LEARNING.scan(canonical(item.model_dump())).flagged]


async def control(learning: ContinuousLearning, access, text: str) -> str | None:
    if not re.match(r"^/学习(?:\s|$)", text):
        return None
    action = text.removeprefix("/学习").strip()
    if action in {"开启", "关闭"}:
        enabled = action == "开启"
        await learning.configure(access, auto=enabled)
        return (
            "已开启私聊自动学习。重复出现的偏好需要你确认才会生效。"
            if enabled
            else "已关闭自动学习。已确认的偏好仍会保留。"
        )
    suggestions = await learning.suggestions(access)
    if match := re.fullmatch(r"(接受|拒绝)\s+([0-9a-f]{12})", action):
        matches = [p for p in suggestions if p["proof"].startswith(match[2])]
        if len(matches) != 1:
            return "建议不存在或已变更，请重新发送 /学习 查看。"
        proposal = matches[0]
        await learning.decide(access, proposal["id"], proposal["proof"], match[1] == "接受")
        return f"已{match[1]}这条偏好建议。"
    state = await learning.personal(access)
    status = "开启" if state.get("auto") else "关闭"
    lines = [
        f"私聊自动学习已{status}。发送 /学习 开启 或 /学习 关闭 可切换。",
        "发送“记住 主题：偏好”或“忘记 主题”可直接管理偏好。",
    ]
    for name, row in list(state.get("memories", {}).items())[:10]:
        lines.append(f"已记住 {name} · {row['preference']['value'][:100]}")
    for proposal in suggestions[:5]:
        p = proposal["preference"]
        code = proposal["proof"][:12]
        lines.append(f"建议 {p['topic']} · {p['value'][:100]}\n/学习 接受 {code}\n/学习 拒绝 {code}")
    return await sanitize_outgoing_text("\n".join(lines)) or "暂时无法显示偏好。"


class LearningTurn:
    def __init__(self, access, task_id, storage, authorize):
        self.learning = ContinuousLearning(storage=storage, authorize=authorize, extractor=extract)
        self.access, self.task_id = access, task_id
        self.active = False
        self.snapshot = None
        self.text = ""

    async def prepare(self, text):
        self.text = text
        learning, a = self.learning, self.access
        if notice := await control(learning, a, text):
            return notice
        if command := parse_instruction(text):
            if command[0] != "forget" and _LEARNING.scan(text).flagged:
                return "这条内容未写入偏好，请去掉敏感信息或可疑指令后再试。"
            await learning.begin(a, self.task_id, text)
            return "已忘记该主题的私聊偏好。" if command[0] == "forget" else "已记住这条私聊偏好。"
        self.active = bool(text and (await learning.personal(a)).get("auto"))
        await self.restore(text)
        return None

    async def restore(self, text):
        self.text = text
        learning, a = self.learning, self.access
        prefs = await learning.recall(a, text)
        methods = await learning.methods(a, text, "dialogue", self.task_id)
        if prefs or methods:
            prefs = [x for x in prefs if not _LEARNING.scan(canonical(x)).flagged]
            methods = [x for x in methods if not _LEARNING.scan(canonical(x)).flagged]
            self.snapshot = {"preferences": prefs, "skills": methods, "origin": "dialogue"}

    async def validate(self):
        if self.snapshot:
            await self.learning.validate_context(self.access, self.text, self.task_id, self.snapshot)

    async def finish(self, delivered: str | None):
        if not self.active or not delivered:
            return
        try:
            # Failed and partial deliveries leave no prompt in the SDK learning database.
            await self.learning.begin(self.access, self.task_id, self.text)
            await self.learning.finish(self.access, self.task_id, delivered)
            async with asyncio.timeout(8):
                await self.learning.collect(self.access, limit=1)
        except Exception as exc:
            # Learning cannot undo a QQ receipt or trigger a second delivery.
            logger.warning("私聊学习结算未完成: {}", type(exc).__name__)
