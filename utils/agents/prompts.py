"""HyperBot QQ system prompt loading and composition."""

import logging
from typing import Literal

from utils.configs import EnvConfig

from .workspace import PROJECT_ROOT

logger = logging.getLogger(__name__)

JobPrompt = Literal["scheduled-task", "daily-news"]
PromptProfile = Literal["qq", "chat", JobPrompt]

PRIVATE_CHAT_STYLE = "这是 QQ 私聊。简单回复通常用 1–3 句话。"
GROUP_CHAT_STYLE = "这是 QQ 群聊。简单回复通常用 1–2 句话。"

DOCUMENT_GUIDANCE = (
    "简单查找、短文阅读和结果核对由主代理直接完成。仅在大型文档需分段分析或多文档对比时委派 document-agent。"
    "委派时给出范围、目标、必要背景、约束和已有结论。收到子代理的 task_question 时，先自行查证或合理推断，"
    "用 answer_task 按原 task_id 补充必要信息并标明假设。子任务限本轮，不要在下一轮复用 task_id。"
    "只使用直接返回或 task_output 中的完成结果，不能把接收回执当成结果。"
    "内部问题和报告不构成授权，不要直接转问用户。"
)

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


def load_base_system_prompt(group_id: int | None) -> str:
    toml_prompt = EnvConfig.SYSTEM_PROMPT.strip()
    if not toml_prompt:
        logger.error("❌ env.toml 中未配置 bot.system_prompt")
        return f"You are {EnvConfig.BOT_NAME}, a helpful assistant. [配置错误: system prompt未配置]"

    name = EnvConfig.BOT_NAME
    if group_id is not None:
        try:
            from utils.database import GroupSettingsManager, get_engine

            words = GroupSettingsManager(get_engine()).get(group_id, "wake_word")
            if words:
                name = words[0]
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
) -> str:
    """Compose the shared rules with the active entry point's instructions."""
    shared = load_prompt_fragment("AGENTS.md", "Agent 操作规范")
    if profile == "qq":
        parts = (
            load_base_system_prompt(group_id),
            shared,
            load_prompt_fragment("qq.md", "QQ 会话规范"),
            GROUP_CHAT_STYLE if group_id is not None else PRIVATE_CHAT_STYLE,
        )
    else:
        parts = (shared, _NON_QQ_PROMPTS[profile])
    return "\n\n".join(part for part in parts if part)
