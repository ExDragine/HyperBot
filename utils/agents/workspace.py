"""Conversation workspace and persistent memory directories."""

import logging
import os
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
logger = logging.getLogger(__name__)


def ensure_dir(path: str) -> str:
    os.makedirs(path, exist_ok=True)
    return path


def prepare_workspace(working_dir: str, workspace_key: str) -> tuple[str, str]:
    for path in (Path(working_dir, "workspaces"), Path(working_dir, "memory")):
        for item in (path, path / workspace_key):
            if item.is_symlink() or item.is_junction():
                raise PermissionError("Invalid workspace directory")
    workspace_dir = ensure_dir(os.path.join(working_dir, "workspaces", workspace_key))
    memory_dir = ensure_dir(os.path.join(working_dir, "memory", workspace_key))
    # QQ groups retain this placeholder for workspace compatibility. Their
    # live notebook is mounted separately by HarnessWorkspace.group_memory_store.
    soul_md = os.path.join(memory_dir, "SOUL.md")
    if os.path.islink(soul_md):
        raise PermissionError("Invalid memory file")
    if os.path.exists(soul_md):
        try:
            with open(soul_md, encoding="utf-8") as existing_memory:
                existing_memory.read()
        except UnicodeDecodeError as exc:
            backup_path = f"{soul_md}.corrupt-{time.time_ns()}"
            os.replace(soul_md, backup_path)
            logger.warning(f"检测到非 UTF-8 的 SOUL memory，已备份并恢复空文件: {soul_md} -> {backup_path} ({exc})")
    if not os.path.exists(soul_md):
        with open(soul_md, "w", encoding="utf-8"):
            pass

    return workspace_dir, memory_dir
