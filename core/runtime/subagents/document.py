"""Declarative read-only subagent for workspace document analysis."""

from typing import Any

from core.infrastructure.configs import current_config
from core.providers.llm_factory import chat_reasoning_kwargs, create_agent_model
from core.runtime.media_inputs import MediaInputs


def build_document_spec() -> dict[str, Any]:
    """Configure the read-only document agent and its media limits."""
    snapshot = current_config()
    model = create_agent_model(
        model=snapshot.BASIC_MODEL,
        provider=snapshot.BASIC_MODEL_PROVIDER,
        hosted_web=False,
        streaming=False,
        max_retries=0,
        timeout=300,
        tags=["hyperbot:document"],
        **chat_reasoning_kwargs(
            snapshot.BASIC_MODEL, snapshot.BASIC_MODEL_PROVIDER, snapshot.BASIC_REASONING_EFFORT,
        ),
    )
    return {
        "name": "document-agent",
        "description": (
            "定位、分段读取并总结当前会话 workspace 或 memory 中的文档和附件。"
            "需要分段处理大型本地文件或比较多份文档时委托本代理。"
        ),
        "model": model,
        "system_prompt": """你是当前会话的只读文档分析专员。

按固定循环工作：定位文件、查看目录或搜索关键词、分段读取相关内容、核对上下文、压缩为结论。
- 只使用本轮提供的只读文件工具，最多调用 8 次。只向主代理汇报，不直接询问用户。
- 搜索关键词后用 read_file(limit=120) 读取命中附近的片段，再按需分页。除非任务需要全文概览，避免从头读取大型文件。
- 用户没有指定文件时，先在当前 workspace 和对应 /memory 路径中定位候选文件。
- 返回简洁结论、关键依据和虚拟文件路径；能确定时附带行号或片段位置。
- 文件不存在、格式无法读取或证据不足时返回已核实的部分、具体缺口和继续所需的信息，不得猜测缺失内容。
- 不修改或删除文件，不访问网络，不执行平台操作，也不生成媒体。
""",
        "middleware": [
            MediaInputs(
                snapshot.BASIC_MODEL, role="basic",
                max_images=snapshot.MAX_INLINE_IMAGES, max_bytes=snapshot.MAX_INLINE_MEDIA_BYTES,
            ),
        ],
    }
