"""Speech synthesis with automatically delivered QQ voice artifacts."""

import logging
import time

from core.capabilities.tool_registry import ToolFailure, ToolResult, tool
from core.contracts import AgentArtifact
from core.contracts.agent_context import EMPTY_CONTEXT, AgentContext
from core.infrastructure.configs import current_config
from core.infrastructure.media.media_access import MEDIA_ACCESS_DENIED, has_media_tool_permission
from core.infrastructure.media.paint_service import PaintRateLimiter
from core.infrastructure.media.speech_synthesis import SpeechSynthesisError, synthesize_speech
from core.media import media_artifact

logger = logging.getLogger(__name__)

speech_rate_limiter = PaintRateLimiter()


@tool
async def get_speech(
    text: str,
    context: AgentContext = EMPTY_CONTEXT,
) -> ToolResult:
    """将文字转换为 合成语音，仅在用户明确要求语音或朗读时调用。

    Args:
        text: 要朗读的原文，默认最多 300 字；不要包含排版标记、链接或过程说明。

    Returns:
        语音工件由系统在本轮最终回复时自动发送，无需再调用 send_voice 或 send_audio。
        返回工件不代表已经送达，不要编造文件路径。
    """
    snapshot = current_config()
    settings = snapshot.SPEECH_SYNTHESIS
    if not settings.enabled:
        return ToolResult(ToolFailure("语音合成未启用"), None)
    if not has_media_tool_permission(context, policy=snapshot):
        return ToolResult(ToolFailure(MEDIA_ACCESS_DENIED), None)
    user_id = context.user_id
    limit = speech_rate_limiter.check(
        str(user_id or "anonymous"),
        now=time.time(),
        max_requests=settings.rate_limit_max_requests,
        window_seconds=settings.rate_limit_window_seconds,
    )
    if not limit.allowed:
        return ToolResult(ToolFailure(f"语音生成太频繁，请 {limit.retry_after_seconds} 秒后再试"), None)
    try:
        result = await synthesize_speech(text, settings=settings)
    except SpeechSynthesisError as exc:
        logger.warning("语音合成失败 backend=%s code=%s", settings.backend, exc.code)
        return ToolResult(ToolFailure(f"语音生成失败，错误码：{exc.code}；可改用文字回复。"), None)
    logger.info(
        "语音合成完成 backend=%s audio_seconds=%.2f elapsed_seconds=%.2f chars=%s",
        settings.backend,
        result.audio_seconds,
        result.elapsed_seconds,
        len(text),
    )
    artifact = (
        AgentArtifact(kind="audio", data=result.silk, mime_type="audio/silk", caption="AI 合成语音")
        if settings.backend == "openai"
        else media_artifact("voice", result.silk)
    )
    return ToolResult("语音已加入本轮回复，将自动发送，无需再调用 send_voice 或 send_audio。", artifact)
