"""Shared per-run Harness controls."""

from pydantic_ai_harness import DetectLoops
from pydantic_ai_harness.detect_loops import LoopDetectedError


def repetition_guard(reads=()) -> DetectLoops:
    """Allow changing query results. Identical parallel calls and unresolved effects stay bounded."""
    queries = frozenset(reads) | {
        "read_file", "list_directory", "find_files", "search_files", "read_work_log", "search_work_log",
        "read_memory", "search_memory", "search_group_memory", "read_plan", "private_task_status",
    }
    warned = set()

    def stop_stalled(ctx, loop):
        if all(name in queries for name in loop.tool_names):
            if loop.pattern == "repeated_call":
                return
            if loop.pattern == "repeated_result" and loop.fingerprints not in warned:
                warned.add(loop.fingerprints)
                ctx.enqueue("同一只读查询连续三次返回相同结果。请使用现有证据、改换查询方法或说明缺口。")
                return
        raise LoopDetectedError(loop)

    return DetectLoops(
        action=stop_stalled, repeated_call_threshold=5, repeated_parallel_call_threshold=5,
        repeated_result_threshold=3, alternating_calls_threshold=None, repeated_text_threshold=None,
        stream_detector=None,
    )


def tool_budgets():
    from pydantic_ai_harness import ToolBudgets

    from utils.configs import EnvConfig

    limits = EnvConfig.AGENT_TOOL_BUDGETS
    return [ToolBudgets(per_tool=dict(limits))] if limits else []
