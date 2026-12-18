"""Declarative read-only subagent for workspace document analysis."""

from typing import Any

from utils.configs import EnvConfig
from utils.llm_factory import chat_reasoning_kwargs
from utils.llm_factory import create_agent_model as create_llm

from ..media_inputs import MediaInputs
from ..tool_errors import tool_error_middleware


def build_document_spec() -> dict[str, Any]:
    """Share model settings and media limits without constructing graph middleware."""
    model = create_llm(
        model=EnvConfig.BASIC_MODEL,
        provider=EnvConfig.BASIC_MODEL_PROVIDER,
        streaming=False,
        max_retries=2,
        timeout=300,
        tags=["frontier:document"],
        **chat_reasoning_kwargs(
            EnvConfig.BASIC_MODEL, EnvConfig.BASIC_MODEL_PROVIDER, EnvConfig.BASIC_REASONING_EFFORT,
        ),
    )
    media_policy = MediaInputs
    if EnvConfig.AGENT_RUNTIME == "deepagents":
        from ..legacy_graph import MediaInputMiddleware

        media_policy = MediaInputMiddleware
    return {
        "name": "document-agent",
        "description": (
            "定位、分段读取并总结当前会话 workspace 或 memory 中的文档和附件。"
            "需要分段处理大型本地文件或比较多份文档时委托本代理。"
        ),
        "model": model,
        "system_prompt": """你是当前会话的只读文档分析专员。

按固定循环工作：定位文件、查看目录或搜索关键词、分段读取相关内容、核对上下文、压缩为结论。
- 只使用本轮提供的只读文件工具，最多进行 8 次工具调用。
- 搜索关键词后用 read_file(limit=120) 读取命中附近的片段，再按需分页。除非任务需要全文概览，避免从头读取大型文件。
- 用户没有指定文件时，先在当前 workspace 和对应 /memory 路径中定位候选文件。
- 返回简洁结论、关键依据和虚拟文件路径；能确定时附带行号或片段位置。
- 文件不存在、格式无法读取或证据不足时如实说明，不得猜测缺失内容。
- 不修改或删除文件，不访问网络，不执行平台操作，也不生成媒体。
""",
        "middleware": [
            media_policy(
                EnvConfig.BASIC_MODEL, role="basic",
                max_images=EnvConfig.MAX_INLINE_IMAGES, max_bytes=EnvConfig.MAX_INLINE_MEDIA_BYTES,
            ),
        ],
    }


def build_document_subagent():
    from deepagents import FilesystemPermission, SubAgent
    from langchain.agents.middleware import ModelCallLimitMiddleware, ToolCallLimitMiddleware

    spec = build_document_spec()
    middleware: list[Any] = [
        tool_error_middleware(all_read_only=True),
        ToolCallLimitMiddleware(run_limit=8, exit_behavior="end"),
        ModelCallLimitMiddleware(run_limit=6, exit_behavior="end"),
        *spec["middleware"],
    ]
    return SubAgent(
        name=spec["name"],
        description=spec["description"],
        model=spec["model"],
        system_prompt=spec["system_prompt"],
        tools=[],
        middleware=middleware,
        permissions=[FilesystemPermission(operations=["write"], paths=["/**"], mode="deny")],
    )
