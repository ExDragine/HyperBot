"""Stateless calculations, with no bridge to the host or other tools."""

import asyncio

from pydantic_monty import AsyncMonty, CollectString, MontyError

from core.capabilities.tool_registry import LocalQuery, ToolFailure

_slots = asyncio.Semaphore(2)


async def monty_calculate(code: str) -> str:
    """在独立 Monty 沙箱运行 Python 子集做计算、排序或统计。用 print 输出结果，单次无状态。
    不能访问宿主文件、网络、QQ 或其他工具。最多 8192 字节代码、4096 字节输出，执行限时 1 秒。
    """
    if not code.strip() or len(code.encode()) > 8192:
        return ToolFailure("请输入非空且不超过 8192 字节的 Python 代码。")
    output = CollectString(max_bytes=4096)
    try:
        async with asyncio.timeout(6), _slots, AsyncMonty(max_processes=1, request_timeout=3) as pool:
            async with pool.checkout(
                limits={
                    "max_feed_duration_secs": 1,
                    "max_memory": 16 * 1024**2,
                    "max_recursion_depth": 100,
                    "max_total_sleep_secs": 0,
                },
            ) as session:
                # Keep the final value in the worker. Only bounded print output crosses the boundary.
                await session.feed_run(code + "\nNone", print_callback=output)
    except (MontyError, TimeoutError, OSError) as exc:
        return ToolFailure(f"计算未完成（{type(exc).__name__}），请检查语法、可用操作和资源限制。")
    return output.output or "没有输出，请使用 print 输出计算结果。"


_monty_calculate = LocalQuery(monty_calculate)
