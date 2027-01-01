"""Filesystem-only Pydantic AI workspace. Host paths never enter the model's namespace."""

import asyncio
import hashlib
import os
import posixpath
import shutil
import tempfile
from functools import wraps
from pathlib import Path, PurePosixPath, PureWindowsPath

import anyio
from pydantic_ai.workspaces import FileEntry, WorkspaceReadOnlyError
from pydantic_ai_harness.memory import FileMemoryStore

from core.concurrency import run_serialized

from .workspace import PROJECT_ROOT


def normalize_virtual_path(path: str) -> str:
    parts = PurePosixPath(path).parts
    if "\\" in path or PureWindowsPath(path).drive or ".." in parts or "\0" in path:
        raise PermissionError("Invalid workspace path")
    if os.name == "nt" and any(os.path.isreserved(part) for part in parts if part != "/"):
        raise PermissionError("Invalid workspace path")
    return posixpath.normpath("/" + path.lstrip("/"))


def _safe_child(root: Path, parts: tuple[str, ...]) -> Path:
    if root.is_symlink() or root.is_junction():
        raise PermissionError("Workspace links are not accessible")
    target = root
    for part in parts:
        target /= part
        if target.is_symlink() or target.is_junction():
            raise PermissionError("Workspace links are not accessible")
    if not target.resolve().is_relative_to(root):
        raise PermissionError("Outside workspace")
    return target


async def _io(operation, *args):
    """Keep host paths out of errors that Harness may send back to the model."""
    try:
        return await anyio.to_thread.run_sync(operation, *args)
    except OSError as exc:
        if exc.filename is None:
            raise
        raise type(exc)(exc.errno, exc.strerror) from None


async def _commit_io(operation):
    # Raw asyncio cancellation cannot stop an active filesystem thread.
    # Keep the resource lock until the rename, unlink or cleanup has finished.
    task = asyncio.create_task(_io(operation))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.gather(task, return_exceptions=True)
        raise


def _notebook_operation(method):
    @wraps(method)
    async def guarded(self, *args, **kwargs):
        return await run_serialized(self.lock_key, lambda: method(self, *args, **kwargs))

    return guarded


class _GroupMemoryStore(FileMemoryStore):
    """All mounts of one notebook share the version check, update and receipt boundary."""

    def __init__(self, root, workspace):
        super().__init__(".", workspace=workspace)
        self.lock_key = f"notebook:{root}"

    # FileMemoryStore's own lock is per instance. Keep reads consistent with
    # receipts and let its expected_version reject stale writes across turns.
    read = _notebook_operation(FileMemoryStore.read)
    write = _notebook_operation(FileMemoryStore.write)
    delete = _notebook_operation(FileMemoryStore.delete)
    get_operation = _notebook_operation(FileMemoryStore.get_operation)
    list_paths = _notebook_operation(FileMemoryStore.list_paths)
    list_child_paths = _notebook_operation(FileMemoryStore.list_child_paths)
    search = _notebook_operation(FileMemoryStore.search)


class HarnessWorkspace:
    """Expose exactly one conversation, its memory, and the read-only skill library.

    A separate memory-store view maps the Harness notebook to SOUL.md. Its
    mutation receipts are private and are never exposed by file tools.
    """

    ref = None

    def __init__(self, root: Path, memory: Path, blocked=(), *, notebook: bool = False, attachments: Path | None = None):
        for mount in (root, memory, PROJECT_ROOT / "skills"):
            if mount.is_symlink() or mount.is_junction():
                raise PermissionError("Invalid workspace mount")
        self.root = root.resolve()
        self.notes = memory.resolve()
        self.memory = attachments.resolve() if attachments else self.notes
        self.skills = (PROJECT_ROOT / "skills").resolve()
        self.blocked = tuple(normalize_virtual_path(p).casefold() for p in blocked)
        self.notebook = notebook
        # A run's tool declarations must come from exactly the manifest Harness scanned.
        self._manifests: dict[str, bytes] = {}

    @staticmethod
    def _group_notebook(directory: Path, scope: str) -> Path:
        if len(scope) != 64 or any(c not in "0123456789abcdef" for c in scope):
            raise ValueError("Invalid group scope")
        return _safe_child(directory.absolute(), ("notebooks", scope))

    @classmethod
    async def clear_group_memory(cls, directory: Path, scope: str):
        root = cls._group_notebook(directory, scope)

        def clear():
            if root.exists():
                shutil.rmtree(root)

        await run_serialized(f"notebook:{root}", lambda: _commit_io(clear))

    @classmethod
    def group_memory_store(cls, directory: Path, scope: str):
        # The authenticated room includes the bot account. Never use the shared
        # attachment mount, which is keyed by group number alone.
        root = cls._group_notebook(directory, scope)
        _safe_child(root, ("main",)).mkdir(parents=True, exist_ok=True)
        return _GroupMemoryStore(root, cls(root, root, notebook=True))

    def memory_store(self):
        # Never let memory search enumerate attachments or recalled messages.
        # Keep the notebook outside both virtual roots, even for reserved-looking keys.
        private = _safe_child(self.notes.parent.parent, ("harness", self.notes.name))
        _safe_child(private, ("main",)).mkdir(parents=True, exist_ok=True)
        return FileMemoryStore(".", workspace=HarnessWorkspace(private, self.notes, notebook=True))

    async def working_dir(self) -> str:
        return "/"

    def _path(self, path: str, *, write: bool = False) -> Path:
        path = normalize_virtual_path(path)
        parts = PurePosixPath(path).parts[1:]
        if any(p.casefold() == ".harness" for p in parts):
            raise PermissionError("Private workspace metadata")
        if any(path.casefold() == p or path.casefold().startswith(p + "/") for p in self.blocked):
            raise PermissionError("Unavailable workspace path")
        if write and not parts:
            raise WorkspaceReadOnlyError("Cannot change workspace root")
        if self.notebook:
            if parts == ("main", "MEMORY.md"):
                return _safe_child(self.memory, ("SOUL.md",))
            return _safe_child(self.root, parts)
        return self._mounted_path(parts, write)

    def _mounted_path(self, parts: tuple[str, ...], write: bool) -> Path:
        if parts[:1] == ("skills",):
            if write:
                raise WorkspaceReadOnlyError("Skills are read-only")
            return _safe_child(self.skills, parts[1:])
        if parts[:1] == ("memory",):
            if len(parts) == 1 and not write:
                return self.memory
            if parts[1:2] != (self.memory.name,):
                raise PermissionError("Other memory namespaces are unavailable")
            if write:
                raise WorkspaceReadOnlyError("Use write_memory to change persistent memory")
            if parts[2:] == ("SOUL.md",):
                return _safe_child(self.notes, parts[2:])
            return _safe_child(self.memory, parts[2:])
        return _safe_child(self.root, parts)

    async def realpath(self, path: str) -> str:
        await _io(self._path, path)
        return normalize_virtual_path(path)

    async def exists(self, path: str) -> bool:
        return await _io(lambda: self._path(path).exists())

    def _entry(self, path: str) -> FileEntry:
        target = self._path(path)
        stat = target.stat()
        directory = target.is_dir()
        return FileEntry(name=posixpath.basename(path), path=path, is_dir=directory, size=None if directory else stat.st_size)

    async def stat(self, path: str) -> FileEntry:
        return await _io(self._entry, normalize_virtual_path(path))

    def _list(self, path: str) -> list[FileEntry]:
        if path == "/memory" and not self.notebook:
            return [self._entry(f"/memory/{self.memory.name}")]
        names = {p.name for p in self._path(path).iterdir()}
        if path == "/":
            names.update({"main"} if self.notebook else {"skills", "memory"})
        if self.notebook and path == "/main":
            names.add("MEMORY.md")
        entries = []
        for name in sorted(names):
            try:
                entries.append(self._entry(posixpath.join(path, name)))
            except (PermissionError, FileNotFoundError):
                continue
        return entries

    async def list_dir(self, path: str) -> list[FileEntry]:
        return await _io(self._list, normalize_virtual_path(path))

    def scanned_manifest(self, path: str) -> bytes | None:
        """Only return bytes from this run's validated built-in skill reads."""
        return self._manifests.get(path)

    async def read_bytes(self, path: str, *, limit: int | None = None) -> bytes:
        def read():
            target = self._path(path)
            if target.exists() and not target.is_file():
                raise IsADirectoryError(path)
            manifest = target.name == "SKILL.md" and target.parent.parent == self.skills
            if manifest and path in self._manifests:
                data = self._manifests[path]
            else:
                with target.open("rb") as stream:
                    data = stream.read() if limit is None else stream.read(limit + 1)
            if limit is not None and len(data) > limit:
                raise ValueError("File exceeds read limit")
            return self._manifests.setdefault(path, data) if manifest else data

        return await _io(read)

    async def write_bytes(self, path: str, data: bytes) -> None:
        def write():
            target = self._path(path, write=True)
            target.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as staged:
                try:
                    staged.write(data)
                    staged.close()
                    os.replace(staged.name, target)
                finally:
                    Path(staged.name).unlink(missing_ok=True)

        await _commit_io(write)

    async def revision(self, path: str) -> str | None:
        """Match FileSystem's content_hash without loading a whole file into memory."""
        def read_revision():
            target = self._path(path)
            if not target.is_file():
                return None
            with target.open("rb") as stream:
                return hashlib.file_digest(stream, "sha256").hexdigest()[:12]

        try:
            return await _io(read_revision)
        except (OSError, ValueError):
            return None

    async def make_dir(self, path: str) -> None:
        if normalize_virtual_path(path) == "/":
            return
        await _commit_io(lambda: self._path(path, write=True).mkdir(parents=True, exist_ok=True))

    async def remove(self, path: str) -> None:
        await _commit_io(lambda: self._path(path, write=True).unlink())
