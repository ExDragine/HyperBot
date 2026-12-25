"""Inspect one Atlas task without loading the bot, its config or any message snapshots."""

import argparse
import hashlib
import json
import re
import sqlite3
from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

DEFAULT_DB = Path("cache/hyperbot/private/tasks.sqlite")
STATES = {"queued", "running", "paused", "blocked", "waiting", "failed", "completed", "cancelled", "expired"}
REASONS = {
    "step budget", "start budget", "configuration changed", "waiting for external tool", "waiting for team",
    "goal authorization changed", "Denied", "Conflict", "Stale", "Unconfirmed", "AgentBudgetExceeded",
    "UsageLimitExceeded", "ModelContextWindowExceededError", "UnexpectedModelBehavior", "ModelHTTPError",
    "ModelTimeoutError", "ModelConnectionError", "ModelRateLimitError", "ModelAuthenticationError",
    "ModelNotFoundError", "ModelRequestRejectedError", "ModelQuotaExceededError", "ContextOverflowError",
    "ModelAPIError", "TimeoutError", "ConnectionError", "CancelledError", "ReadTimeout", "ConnectTimeout",
    "ValidationError", "ValueError", "KeyError", "TypeError", "RuntimeError", "OperationalError", "OSError",
}


class DiagnosticError(ValueError):
    """Only these messages are safe to display verbatim."""


def reason_code(value):
    # Step events store repr(exception), which may embed the entire request or tool response.
    if not value:
        return None
    name = value.partition("(")[0]
    return name if name in REASONS else "other"


def read_only(path):
    return closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True))


def recent_runs(path):
    if not path.is_file():
        return None
    with read_only(path) as db:
        # A model run can complete even if the subsequent Atlas review blocks delivery.
        runs = db.execute("""
            SELECT run_id, max(step_index), sum(kind='model_request_started'),
                   sum(kind='tool_call_started'), max(kind='run_completed'), max(kind='run_failed')
            FROM events GROUP BY run_id ORDER BY max(seq) DESC LIMIT 5
        """)
        results = []
        for run, step, requests, tools, completed, failed in runs:
            errors = db.execute("""
                SELECT error FROM events WHERE run_id=? AND error IS NOT NULL ORDER BY seq DESC LIMIT 5
            """, (run,))
            results.append({
                "status": "failed" if failed else "completed" if completed else "unfinished",
                "last_step": int(step), "model_requests": requests, "tools": tools,
                "errors": [reason_code(error) for (error,) in errors],
            })
        return results[::-1]


def work_log_stats(db, owner, task_id):
    # Keep the log inside SQLite. A single task_parts row can contain hundreds of tool results.
    entries, total, largest, incomplete = db.execute("""
        SELECT count(*), coalesce(sum(chars), 0), coalesce(max(chars), 0), coalesce(sum(incomplete), 0)
        FROM (
            SELECT length(json_extract(e.value, '$.content')) AS chars,
                   json_extract(e.value, '$.complete') = 0 AS incomplete
            FROM task_parts p, json_each(p.body) e
            WHERE p.owner=? AND p.item=? AND p.field='work_log'
        )
    """, (owner, task_id)).fetchone()
    return {"entries": entries, "content_chars": total, "largest_entry_chars": largest, "incomplete": incomplete}


def diagnose(path, task_id):
    if not re.fullmatch(r"[a-f0-9]{16}", task_id):
        raise DiagnosticError("请从 /atlas 列表复制完整的 16 位任务编号。")
    if not path.is_file():
        raise DiagnosticError("未找到任务库。请在机器人运行目录执行，或用 --db 指定 tasks.sqlite。")
    with read_only(path) as db:
        db.execute("BEGIN")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        matches = db.execute(
            "SELECT id, json_extract(body, ?) AS item FROM partitions WHERE item IS NOT NULL LIMIT 2",
            (f'$.tasks."{task_id}"',),
        ).fetchall()
        if len(matches) != 1:
            raise DiagnosticError("未找到唯一任务。请检查任务编号、机器人实例及私聊或群聊目录。")
        owner, body = matches[0]
        row = json.loads(body)
        receipts = row.get("receipts", {})
        work_log = None
        if version >= 2:
            work_log = work_log_stats(db, owner, task_id)
            part = db.execute(
                "SELECT body FROM task_parts WHERE owner=? AND item=? AND field='receipts'", (owner, task_id)
            ).fetchone()
            if part:
                receipts = json.loads(part[0])
    task = row["task"]
    usage = row.get("harness_usage", {})
    rounds = row.get("budget_rounds", [])
    baseline = rounds[-1] if rounds else {}
    # Same canonical pair as hyperbot.atlas.advanced.step_file, with no SDK dependency.
    key = json.dumps([owner, task_id], ensure_ascii=False, separators=(",", ":")).encode()
    steps = path.with_name("steps-" + hashlib.sha256(key).hexdigest() + ".sqlite")
    events = [
        [datetime.fromtimestamp(at, timezone(timedelta(hours=8))).isoformat(timespec="seconds"), status, int(rev)]
        for at, status, rev in row.get("events", [])[-20:] if status in STATES
    ]
    try:
        runs = recent_runs(steps)
    except (sqlite3.Error, OSError, TypeError, ValueError, AttributeError):
        runs = "unavailable"
    return {
        "schema": version, "task_id": task_id, "delegated": bool(task.get("delegated")),
        "status": task["status"] if task["status"] in STATES else "unknown",
        "reason": reason_code(task.get("reason")), "events": events,
        "round": len(rounds) + 1,
        "round_requests": int(usage.get("requests", 0)) - int(baseline.get("requests", 0)),
        "round_tools": int(usage.get("tools", 0)) - int(baseline.get("tools", 0)),
        "calls": int(task.get("calls", 0)), "requests": int(usage.get("requests", 0)),
        "tools": int(usage.get("tools", 0)), "starts": int(row.get("starts", 0)),
        "retries": int(row.get("retries", 0)), "questions": len(task.get("questions", [])),
        "review_code": "REVIEW_DENIED" if (row.get("qq_review") or {}).get("code") == "REVIEW_DENIED" else None,
        "plan_steps": len(row.get("plan", [])),
        "unfinished_steps": sum(item.get("status") != "completed" for item in row.get("plan", [])),
        "deferred": bool(row.get("deferred")), "attempted_writes": len(row.get("effects", {})),
        "receipts": Counter(
            item["status"] for item in receipts.values() if item.get("status") in {"succeeded", "failed", "uncertain"}
        ),
        "work_log": work_log, "step_file": steps.name if steps.is_file() else None, "recent_runs": runs,
    }


def main():
    parser = argparse.ArgumentParser(description="只读检查一个 Atlas 任务，输出脱敏的状态、用量和异常类别。")
    parser.add_argument("task_id", help="/atlas 列表中的完整任务编号")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB, help=f"任务库路径，默认 {DEFAULT_DB}")
    args = parser.parse_args()
    try:
        report = diagnose(args.db, args.task_id)
    except DiagnosticError as exc:
        parser.error(str(exc))
    except (sqlite3.Error, OSError, LookupError, ValueError, TypeError, AttributeError, OverflowError):
        parser.error("无法读取任务库，请检查 SQLite 权限、数据库版本及文件是否完整。")
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
