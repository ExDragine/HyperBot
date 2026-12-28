import logging
import time

from utils.agents.artifacts import media_artifact
from utils.tool_registry import ToolFailure, ToolResult, tool

logger = logging.getLogger(__name__)


@tool
async def aurora_live() -> ToolResult:
    """获取北极光实时图像

    Returns:
        ToolResult: (描述信息, 图片消息段)
    """
    start_time = time.time()
    logger.info("🛠️ 调用工具: aurora_live")

    try:
        url = "https://auroramax.phys.ucalgary.ca/recent/recent_1080p.jpg"
        result = media_artifact("image", url=url)
        end_time = time.time()
        logger.info(f"✅ 工具执行成功: aurora_live (耗时: {end_time - start_time:.2f}s)")
        return ToolResult("成功获取北极光实时图像", result)
    except Exception as e:
        end_time = time.time()
        logger.error(f"💥 工具执行异常: aurora_live - {str(e)} (耗时: {end_time - start_time:.2f}s)")
        return ToolResult(ToolFailure("获取北极光实时图像失败，请稍后再试。"), None)
