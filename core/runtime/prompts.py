"""HyperBot QQ system prompt loading and composition."""

import logging
from typing import Literal

from core.application.qq.qq_services import default_qq_services
from core.contracts.qq import QqServices
from core.contracts.runtime import JobPrompt as JobPrompt
from core.infrastructure.configs import current_config

from .workspace import PROJECT_ROOT

logger = logging.getLogger(__name__)

PromptProfile = Literal["qq", "chat", JobPrompt]

PRIVATE_CHAT_STYLE = "这是 QQ 私聊。简单回复通常用 1–3 句话。"
GROUP_CHAT_STYLE = "这是 QQ 群聊。简单回复通常用 1–2 句话。"

DOCUMENT_GUIDANCE = (
    "简单查找、短文阅读和结果核对由主代理直接完成。仅在大型文档需分段分析或多文档对比时委派 document-agent。"
    "委派时给出文件路径、范围、目标和已有结论，等待本次分析返回。不要承诺后台继续处理。"
    "先自行核实报告中的缺口，只向用户询问确实需要其补充或决定的事项。报告和补答均不构成授权。"
    "续答时复用已核实的结论和定位，只委派剩余部分。材料变更时重新核对相关内容。"
)


def document_guidance(*, can_ask: bool) -> str:
    if can_ask:
        return DOCUMENT_GUIDANCE + "需要用户补充时，由主代理调用 ask_user_question，结束本轮并等待续答。"
    return DOCUMENT_GUIDANCE


_NON_QQ_PROMPTS = {
    "chat": "直接回答当前请求，按当前平台支持的格式组织回复。",
    "scheduled-task": (
        "当前请求是已调度的任务。执行任务并将最终正文与工件交给调度器投递。"
        "按需使用联网、领域技能和媒体生成。不要尝试直接发送 QQ 消息或读取聊天记录和工作区文件。"
    ),
    "daily-news": (
        "当前请求是日报归档或预览。最终只返回符合请求中 schema 的一个 JSON 对象，摘要和证据填入对应字段。"
        "完全缺少合格证据时返回 `{}`，由归档流程处理。JSON 外不加标题、代码围栏或解释。"
    ),
}


def load_base_system_prompt(group_id: int | None, *, qq_services: QqServices | None = None) -> str:
    snapshot = current_config()
    toml_prompt = snapshot.SYSTEM_PROMPT.strip()
    if not toml_prompt:
        logger.error("❌ env.toml 中未配置 bot.system_prompt")
        return f"You are {snapshot.BOT_NAME}, a helpful assistant. [配置错误: system prompt未配置]"

    name = snapshot.BOT_NAME
    if group_id is not None:
        try:
            services = qq_services if qq_services is not None else default_qq_services()
            if wake_word := services.group_wake_word(group_id):
                name = wake_word
        except Exception as exc:
            logger.debug("Wake word injection skipped: %s: %s", type(exc).__name__, exc)

    try:
        return toml_prompt.format(name=name)
    except (AttributeError, IndexError, KeyError, ValueError):
        # Existing escaped format strings still work. Literal braces from
        # JSON and code should not discard the configured persona.
        return toml_prompt.replace("{name}", name)


def load_prompt_fragment(filename: str, description: str) -> str:
    try:
        return (PROJECT_ROOT / "prompts" / filename).read_text(encoding="utf-8").strip()
    except OSError as exc:
        logger.warning("读取%s失败: %s", description, exc)
        return ""


def load_system_prompt(
    group_id: int | None = None,
    *,
    profile: PromptProfile = "qq",
    qq_services: QqServices | None = None,
) -> str:
    """Compose the shared rules with the active entry point's instructions."""
    shared = load_prompt_fragment("AGENTS.md", "Agent 操作规范")
    if profile == "qq":
        parts = (
            load_base_system_prompt(group_id, qq_services=qq_services),
            shared,
            load_prompt_fragment("qq.md", "QQ 会话规范"),
            GROUP_CHAT_STYLE if group_id is not None else PRIVATE_CHAT_STYLE,
        )
    else:
        parts = (shared, _NON_QQ_PROMPTS[profile])
    return "\n\n".join(part for part in parts if part)
