import logging
import time
from typing import Literal

from core.capabilities.tool_helpers import ToolStateView
from core.capabilities.tool_registry import ToolFailure, ToolResult, tool
from core.contracts import AgentArtifact
from core.contracts.agent_context import EMPTY_CONTEXT, AgentContext
from core.infrastructure.configs import current_config
from core.infrastructure.media.media_access import MEDIA_ACCESS_DENIED, has_media_tool_permission
from core.infrastructure.media.paint_service import ImageOptionError, ImageOptions, paint
from core.infrastructure.media.paint_service import PaintRateLimitResult as PaintRateLimitResult
from core.infrastructure.media.paint_service import agent_paint_rate_limiter as paint_rate_limiter
from core.media import detect_mime_type

logger = logging.getLogger(__name__)

PaintMode = Literal["auto", "generate", "edit"]


@tool
async def get_paint(
    prompt: str,
    mode: PaintMode = "auto",
    state: dict | None = None,
    context: AgentContext = EMPTY_CONTEXT,
    options: ImageOptions | None = None,
) -> ToolResult:
    """生成或编辑图片。

    成功返回的图片工件会由系统在本轮最终回复时自动发送。
    无需再调用 send_image 或 send_file，也不要为生成结果编造路径或 URL。
    仅在用户明确要求输出格式、复杂度或标注编辑时填写 options。GIF 以图片消息发送，SVG 以文件发送。
    图片尺寸和横竖比例由图片模型根据提示词及参考图自动选择。
    默认自动使用当前请求（含引用）的原图；改图必须保留原图，不要用文字描述替代。

    Args:
        prompt: 绘画提示词，描述要生成或修改成什么样子
        mode: auto 默认有图就编辑、无图就生成；改图用 edit，无原图时明确失败；只有用户明确要不参考原图的新图时才用 generate

        options: 可选格式和生成参数。标注编辑时，最后一张参考图用作透明标注层。

    Returns:
        (描述信息, 待自动发送的图片工件)；返回工件不代表已送达。
    """
    start_time = time.time()
    logger.info(f"🛠️ 调用工具: paint, 参数: mode={mode}, prompt_length={len(prompt)}")

    snapshot = current_config()
    if snapshot.PAINT_MODULE_ENABLED is False:
        return ToolResult(ToolFailure("绘画功能未启用"), None)
    if not has_media_tool_permission(context, policy=snapshot):
        return ToolResult(ToolFailure(MEDIA_ACCESS_DENIED), None)
    if not snapshot.PAINT_MODEL:
        return ToolResult(ToolFailure("还没有配置绘图模型，本次未提交。"), None)

    state_view = ToolStateView(state)
    rate_limit = paint_rate_limiter.check(
        context.user_id or "tool",
        now=time.time(),
        max_requests=snapshot.PAINT_RATE_LIMIT_MAX_REQUESTS,
        window_seconds=snapshot.PAINT_RATE_LIMIT_WINDOW_SECONDS,
    )
    if not rate_limit.allowed:
        return ToolResult(ToolFailure(f"画得太快了，{rate_limit.retry_after_seconds} 秒后再试吧"), None)

    reference_images = []
    if mode != "generate":
        reference_images = state_view.binary_inputs("image_inputs") or [
            media.data for media in state_view.iter_media("image_url", "image_url", "data:image/")
        ]
    if mode == "edit" and not reference_images:
        return ToolResult(ToolFailure("没有可编辑的图片，本次未生成图片。请在当前消息中附带图片或回复引用一张图片；不要用文生图替代改图。"), None)

    try:
        image = await paint(prompt, reference_images) if options is None else await paint(prompt, reference_images, options=options)
    except ImageOptionError as exc:
        return ToolResult(ToolFailure(str(exc)), None)
    end_time = time.time()
    if not image:
        logger.warning(f"⚠️ 工具执行失败: paint (耗时: {end_time - start_time:.2f}s)")
        # A missing result does not tell us whether the provider accepted the request.
        return ToolResult(ToolFailure("图片生成失败", cause=RuntimeError("Image result unavailable")), None)

    output_format = options.output_format if options else "png"
    if output_format == "svg":
        result = AgentArtifact(kind="file", data=image, mime_type="image/svg+xml", name="generated.svg")
    else:
        mime = detect_mime_type(image, kind="image", declared_mime=f"image/{output_format}")
        result = AgentArtifact(kind="image", data=image, mime_type=mime)
    action = "编辑" if reference_images else "生成"
    logger.info(f"✅ 工具执行成功: paint (耗时: {end_time - start_time:.2f}s)")
    return ToolResult(f"成功{action}图片，已加入本轮回复，将自动发送，无需再调用 send_image 或 send_file。提示词：{prompt}", result)
