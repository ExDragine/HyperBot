"""Local object operations scoped to managed attachment directories."""
import logging
import os
import time
from contextlib import suppress
from pathlib import Path
from typing import Protocol

from core.infrastructure.paths import state_dir

logger = logging.getLogger(__name__)


class StagedWrite(Protocol):
    def install(self) -> None: ...
    def rollback(self) -> None: ...
    def finish(self) -> None: ...


class ObjectStorage(Protocol):
    def stage(self, key: str, data: bytes) -> StagedWrite: ...
    def read(self, key: str) -> bytes: ...
    def exists(self, key: str) -> bool: ...
    def reference_keys(self, key: str) -> set[str]: ...
    def delete(self, key: str) -> None: ...


class LocalObjects:
    def _path(self, key: str) -> Path:
        root = state_dir().absolute() / "sandbox" / "memory"
        path = Path(key).absolute()
        relative = path.relative_to(root)
        if len(relative.parts) < 3 or relative.parts[1] not in {"images", "audio", "videos", "files"}:
            raise ValueError("Unmanaged attachment path")
        if ".." in relative.parts or path.resolve() != path or root.resolve() != root:
            raise ValueError("Attachment path traverses a link")
        return path

    def stage(self, key: str, data: bytes) -> StagedWrite:
        return _PendingFileWrite(str(self._path(key)), data)

    def read(self, key: str) -> bytes:
        return self._path(key).read_bytes()

    def exists(self, key: str) -> bool:
        try:
            return self._path(key).is_file()
        except (OSError, ValueError):
            return False

    def reference_keys(self, key: str) -> set[str]:
        """Historical uploads used absolute paths, downloaded media used relative paths."""
        path = self._path(key)
        keys = {key, str(path), path.as_posix()}
        if path.is_relative_to(Path.cwd()):
            relative = path.relative_to(Path.cwd())
            keys.update((str(relative), relative.as_posix()))
        return keys

    def delete(self, key: str) -> None:
        path = self._path(key)
        path.unlink(missing_ok=True)
        root = state_dir().absolute() / "sandbox" / "memory"
        for directory in path.parents:
            if directory == root:
                break
            try:
                directory.rmdir()
            except OSError:
                break


class _PendingFileWrite:
    """Stage one attachment write and make replacement rollback-capable."""

    def __init__(self, target_path: str, data: bytes):
        self.target_path = target_path
        suffix = f"{os.getpid()}-{time.time_ns()}"
        self.temp_path = f"{target_path}.hyperbot-pending-{suffix}"
        self.backup_path: str | None = None
        self.installed = False
        os.makedirs(os.path.dirname(target_path), exist_ok=True)
        try:
            with open(self.temp_path, "xb") as file:
                file.write(data)
                file.flush()
                os.fsync(file.fileno())
        except Exception:
            self._remove(self.temp_path)
            raise

    @staticmethod
    def _remove(path: str | None) -> None:
        if path is None:
            return
        with suppress(FileNotFoundError):
            os.remove(path)

    def install(self) -> None:
        if os.path.exists(self.target_path):
            self.backup_path = f"{self.target_path}.hyperbot-backup-{os.getpid()}-{time.time_ns()}"
            os.replace(self.target_path, self.backup_path)
        try:
            os.replace(self.temp_path, self.target_path)
            self.installed = True
        except Exception:
            if self.backup_path is not None:
                os.replace(self.backup_path, self.target_path)
                self.backup_path = None
            raise

    def rollback(self) -> None:
        if self.backup_path is not None and os.path.exists(self.backup_path):
            os.replace(self.backup_path, self.target_path)
            self.backup_path = None
        elif self.installed:
            self._remove(self.target_path)
        self._remove(self.temp_path)

    def finish(self) -> None:
        for path in (self.backup_path, self.temp_path):
            try:
                self._remove(path)
            except OSError as exc:
                logger.warning("附件原子写入临时文件清理失败 %s: %s", path, exc)
