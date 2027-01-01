import logging
import time
from typing import Literal

from core.capabilities.tool_helpers import ToolStateView
from core.capabilities.tool_registry import ToolFailure, ToolResult, tool
from core.contracts import AgentArtifact
from core.contracts.agent_context import EMPTY_CONTEXT, AgentContext
from core.infrastructure.configs import current_config
from core.infrastructure.media.media_access import MEDIA_ACCESS_DENIED, has_media_tool_permission
from core.infrastructure.media.paint_service import PaintRateLimiter
from core.infrastructure.media.paint_service import PaintRateLimitResult as PaintRateLimitResult
from core.infrastructure.media.video_service import MediaReference as MediaReference
from core.infrastructure.media.video_service import VideoGenerationResult as VideoGenerationResult
from core.infrastructure.media.video_service import generate_video
from core.media import detect_mime_type

logger = logging.getLogger(__name__)

video_rate_limiter = PaintRateLimiter()
VideoInputType = Literal["text", "image", "video"]


def _video_artifact(generated: VideoGenerationResult | None) -> AgentArtifact | None:
    if generated is None:
        return None
    if generated.raw:
        mime = detect_mime_type(generated.raw, kind="video")
        return AgentArtifact(kind="video", data=generated.raw, mime_type=mime)
    if generated.url:
        return AgentArtifact(kind="video", data=b"", mime_type="application/octet-stream", url=generated.url)
    return None


@tool
async def get_video(
    prompt: str,
    input_type: VideoInputType = "text",
    state: dict | None = None,
    context: AgentContext = EMPTY_CONTEXT,
) -> ToolResult:
    """生成视频。

    成功返回的视频工件会由系统在本轮最终回复时自动发送。
    无需再调用 send_video 或 send_file，也不要为生成结果编造路径或 URL。

    Args:
        prompt: 视频生成提示词，描述要生成什么视频
        input_type: text 表示纯文字生成视频，image 表示用当前消息图片生成视频，video 表示用当前消息视频扩展视频

    Returns:
        (描述信息, 待自动发送的视频工件)；返回工件不代表已送达。
    """
    start_time = time.time()
    logger.info("🛠️ 调用工具: video, input_type=%s, prompt_length=%s", input_type, len(prompt))

    snapshot = current_config()
    if snapshot.VIDEO_MODULE_ENABLED is False:
        return ToolResult(ToolFailure("视频功能没开"), None)
    if not has_media_tool_permission(context, policy=snapshot):
        return ToolResult(ToolFailure(MEDIA_ACCESS_DENIED), None)
    if not snapshot.VIDEO_MODEL:
        return ToolResult(ToolFailure("还没有配置视频模型，本次未提交。"), None)

    state_view = ToolStateView(state)
    rate_limit = video_rate_limiter.check(
        context.user_id or "tool",
        now=time.time(),
        max_requests=snapshot.VIDEO_RATE_LIMIT_MAX_REQUESTS,
        window_seconds=snapshot.VIDEO_RATE_LIMIT_WINDOW_SECONDS,
    )
    if not rate_limit.allowed:
        return ToolResult(ToolFailure(f"视频生成得太快了，{rate_limit.retry_after_seconds} 秒后再试吧"), None)

    image_input = None
    video_input = None
    if input_type == "image":
        image_input = state_view.latest_binary("image_inputs", "image/jpeg")
        image_input = image_input or next(
            state_view.iter_media("image_url", "image_url", "data:image/", reverse=True), None
        )
    if input_type == "video":
        video_input = state_view.latest_binary("video_inputs", "video/mp4")
        video_input = video_input or next(
            state_view.iter_media("video_url", "video_url", "data:video/", reverse=True), None
        )
    if input_type == "image" and image_input is None:
        return ToolResult(ToolFailure("没有可用的图片，请在当前消息中附带图片"), None)
    if input_type == "video" and video_input is None:
        return ToolResult(ToolFailure("没有可用的视频，请在当前消息中附带视频"), None)

    generated = await generate_video(prompt, image=image_input, video=video_input)
    result = _video_artifact(generated)
    end_time = time.time()
    if not result:
        logger.warning(f"⚠️ 工具执行失败: video (耗时: {end_time - start_time:.2f}s)")
        # A job can still be running after polling or downloading fails.
        return ToolResult(ToolFailure("视频生成失败了", cause=RuntimeError("Video result unavailable")), None)

    logger.info(f"✅ 工具执行成功: video (耗时: {end_time - start_time:.2f}s)")
    return ToolResult(f"视频生成OK了，已加入本轮回复，将自动发送，无需再调用 send_video 或 send_file。提示词：{prompt}", result)
