"""Exact-action approvals for anonymous page reads and disposable Python jobs."""

from __future__ import annotations

import asyncio
import os
import re
from contextlib import suppress
from typing import Literal
from uuid import uuid4

from pydantic import Field

from ..core import Conflict, Denied, Model, Stale, canonical, check_payload, digest, invoke
from .coordinator import TaskComponent


class Operation(Model):
    kind: Literal["page", "python", "terminal", "files", "browser", "connector", "session", "desktop"]
    payload: str = Field(min_length=1, max_length=3000)
    runtime: str = Field(default="", max_length=256)


class DesktopResult(Model):
    text: str
    files: dict[str, str]


def fileset(files):
    if (
        len(files) > 20
        or len(canonical(files).encode()) > 32768
        or any(not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,79}", k) for k in files)
    ):
        raise Denied("workspace file limit or name")
    return files


class Computer(TaskComponent):
    """The host supplies trusted implementations. Approvals never grant general tool access."""

    async def allow_read(self, a, alias, fingerprint, *, days=30):
        """The host must restrict this grant to one configured, read-only alias."""
        if not alias or not 0 <= days <= 30 or (days and not fingerprint):
            raise ValueError("read grant")
        await self.guard(a, "computer_manage", id=alias, mode="read_grant", signature=fingerprint, days=days)

        def update(s):
            grants = s.setdefault("read_grants", {})
            if days:
                grants[alias] = dict(fingerprint=fingerprint, until=self.clock() + 86400 * days)
            else:
                grants.pop(alias, None)

        await self._db(a, update)

    async def permits_read(self, a, alias, fingerprint):
        await self.guard(a, "computer_read")
        grant = (await self._db(a)).get("read_grants", {}).get(alias, {})
        return grant.get("until", 0) > self.clock() and grant.get("fingerprint") == fingerprint

    async def files(self, a):
        await self.guard(a, "computer_read")
        return (await self._db(a)).get("desktop", {})

    async def list(self, a):
        await self.guard(a, "computer_read")
        return list((await self._db(a)).get("operations", {}).values())

    async def apply_files(self, a, operation, revision, handler, *, active=None):
        """Commit a task-approved terminal action against the exact approved file revision."""
        if operation.kind not in {"files", "terminal"}:
            raise Denied("file handler")
        await self.guard(a, "task_files", signature=digest(operation.model_dump(), revision))
        files = await self.files(a)
        if digest(files) != revision:
            raise Stale("workspace changed")
        result = DesktopResult.model_validate(await invoke(handler, operation, files))
        fileset(result.files)
        check_payload(a, result.model_dump())
        await self.guard(a, "task_files", signature=digest(operation.model_dump(), revision))

        def save(s):
            if active is not None:
                active(s)
            if digest(s.get("desktop", {})) != revision:
                raise Stale("workspace changed")
            s["desktop"] = result.files
            return result.text

        return await self._db(a, save)

    async def propose(self, a, operation: Operation):
        data = Operation.model_validate(operation).model_dump()
        check_payload(a, data)
        await self.guard(a, "computer_propose", operation=data)
        now = self.clock()
        key = uuid4().hex
        row = dict(
            id=key,
            operation=data,
            expires=now + 600,
            status="pending",
            calls=0,
            signature=digest(a.owner, key, data),
        )

        def save(state):
            items = state.setdefault("operations", {})
            for k, old in list(items.items()):
                if old["expires"] <= now:
                    del items[k]
            if data["kind"] in {"files", "terminal"}:
                row["base"] = digest(state.get("desktop", {}))
                row["signature"] = digest(a.owner, key, data, row["base"])
            if len(items) >= 24:
                raise Conflict("operation limit")
            items[key] = row
            return row

        return await self._db(a, save)

    async def revoke(self, a, key):
        await self.guard(a, "computer_manage", id=key, mode="revoke")

        def delete(state):
            del state["operations"][key]

        await self._db(a, delete)

    def _reserve_operation(self, state, a, key, signature, mode, now, token):
        row = state["operations"][key]
        data = row["operation"]
        if (
            signature != row["signature"]
            or signature != digest(a.owner, key, data, *([row["base"]] if "base" in row else []))
            or row["expires"] <= now
        ):
            raise Stale("expired or changed operation")
        if "base" in row and row["base"] != digest(state.get("desktop", {})):
            raise Stale("workspace has changed")
        if row["status"] != ("active" if mode == "refresh" else "pending"):
            raise Conflict("operation not authorized")
        if mode != "once" and data["kind"] != "page":
            raise Denied("only page reads may be remembered")
        if mode == "refresh" and now - row["last"] < 60:
            raise Conflict("refresh cooldown")
        row.update(status="running", token=token, last=now, calls=row["calls"] + 1)
        return Operation.model_validate(data)

    async def _invoke_operation(self, a, handler, operation, state, task):
        files = None
        async with asyncio.timeout(35):
            if "base" in task:
                snapshot = state.get("desktop", {})
                if digest(snapshot) != task["base"]:
                    raise Stale("workspace changed")
                outcome = DesktopResult.model_validate(await invoke(handler, operation, snapshot))
                files = fileset(outcome.files)
                check_payload(a, files)
                result = outcome.text
            else:
                result = await invoke(handler, operation)
        if not isinstance(result, str) or not result.strip() or len(result) > 12000:
            raise Denied("invalid result")
        check_payload(a, result)
        return result, files

    def _commit_operation(self, s, row, files, result, mode, now):
        if files is not None:
            if digest(s.get("desktop", {})) != row["base"]:
                raise Stale("workspace changed during operation")
            s["desktop"] = files
        row["receipt"] = dict(at=self.clock(), hash=digest(result))
        row.update(status="done" if mode == "once" else "active", token=None)
        if mode != "once":
            if mode == "remember":
                row["expires"] = now + 30 * 86400
            row["snapshot"] = result
        return result

    async def execute(self, a, key, *, signature, mode, handler):
        if mode not in {"once", "remember", "refresh"}:
            raise ValueError("mode")
        now = self.clock()
        if mode != "refresh":
            await self.guard(a, "computer_manage", id=key, signature=signature, mode=mode)
        token = uuid4().hex

        def reserve(state):
            return self._reserve_operation(state, a, key, signature, mode, now, token)

        await self.guard(a, "computer_run", id=key, signature=signature, mode=mode)
        operation = await self._db(a, reserve)

        def active(s):
            row = s.get("operations", {}).get(key)
            if not row or row.get("token") != token or row["expires"] <= self.clock():
                raise Stale("operation revoked")
            return row

        try:
            await self.guard(a, "computer_run", id=key, signature=signature, mode=mode)
            state = await self._db(a)
            task = active(state)
            result, files = await self._invoke_operation(a, handler, operation, state, task)
            await self.guard(a, "computer_run", id=key, signature=signature, mode=mode)
        except Exception:

            def fail(s):
                row = active(s)
                row.update(status="failed", token=None)

            await self._db(a, fail)
            raise

        def commit(s):
            return self._commit_operation(s, active(s), files, result, mode, now)

        return await self._db(a, commit)


class DockerPython:
    """Run code via stdin with a locally installed, operator-pinned Linux image."""

    def __init__(self, image: str):
        if not re.fullmatch(r"[a-z0-9][a-z0-9./_:-]*@sha256:[0-9a-f]{64}", image):
            raise ValueError("a pinned image digest is required")
        self.image = image

    def command(self, name):
        return (
            "docker",
            "run",
            "--rm",
            "--pull=never",
            "-i",
            "--name",
            name,
            "--network=none",
            "--read-only",
            "--user=65534:65534",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--memory=128m",
            "--memory-swap=128m",
            "--cpus=0.5",
            "--pids-limit=16",
            "--tmpfs=/tmp:rw,noexec,nosuid,nodev,size=8m",
            "--workdir=/tmp",
            "--log-driver=none",
            "--entrypoint=python",
            self.image,
            "-I",
            "-B",
            "-u",
            "-",
        )

    async def run(self, operation: Operation):
        if operation.kind != "python" or operation.runtime != self.image:
            raise Denied("wrong runtime")
        return await self._run(operation.payload, 10000)

    async def test(self, source: str):
        """Execute a version-pinned program with the same constraints as a single Python action."""
        if not source or len(source) > 60000:
            raise ValueError("invalid program")
        return await self._run(source, 10000)

    async def _run(self, payload, limit):
        name = "hyperbot-" + uuid4().hex
        process = await asyncio.create_subprocess_exec(
            *self.command(name),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            limit=16384,
        )
        try:
            if process.stdin is None or process.stdout is None:
                raise RuntimeError("missing pipes")
            async with asyncio.timeout(12):
                process.stdin.write(payload.encode())
                await process.stdin.drain()
                process.stdin.close()
                data = bytearray()
                while chunk := await process.stdout.read(4096):
                    data.extend(chunk)
                    if len(data) > limit:
                        raise Denied("output limit")
                if await process.wait():
                    raise Denied("Python execution failed")
                return data.decode("utf8", "replace") or "(no output)"
        finally:
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.kill()
                async with asyncio.timeout(6):
                    cleanup = await asyncio.create_subprocess_exec(
                        "docker",
                        "rm",
                        "-f",
                        name,
                        stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.DEVNULL,
                    )
                    await cleanup.wait()
                    await process.wait()

    async def terminal(self, operation: Operation, files: dict[str, str]):
        """The script and all files cross the isolation boundary through stdin only."""
        if operation.kind != "terminal" or operation.runtime != self.image:
            raise Denied("wrong terminal runtime")
        data = canonical([operation.payload, fileset(files)])
        response = await self._run("data=" + repr(data) + "\n" + _TERMINAL, 65536)
        result = DesktopResult.model_validate_json(response)
        fileset(result.files)
        return result


_TERMINAL = """
import json,subprocess,pathlib,os
cmd,files=json.loads(data)
os.mkdir('work')
os.chdir('work')
for key,text in files.items():
    pathlib.Path(key).write_text(text,encoding='utf8')
with open('../log','w+b') as log:
    subprocess.run(['/bin/sh','-s'],input=cmd.encode(),stdout=log,stderr=subprocess.STDOUT,timeout=8,check=True)
    log.seek(0)
    output=log.read(10001)
    if len(output)>10000:
        raise ValueError('log limit')
files={}
for path in pathlib.Path('.').iterdir():
    if path.is_symlink() or not path.is_file() or path.stat().st_size>32768 or len(files)>=20:
        raise ValueError('only small text files')
    files[path.name]=path.read_text(encoding='utf8')
print(json.dumps(dict(files=files,text=output.decode('utf8','replace').strip() or '(no output)'),ensure_ascii=False))
"""


def edit_files(operation: Operation, files: dict[str, str]):
    """Bounded flat UTF-8 workspace. No file paths on the host."""
    if operation.kind != "files":
        raise Denied("expected files operation")
    action, _, arg = operation.payload.partition(" ")
    name, _, body = arg.partition(" ")
    items = files.copy()
    if action == "list":
        text = "\n".join(sorted(items)) or "(empty)"
    elif action == "read":
        text = items[name] or "(empty)"
    elif action == "write":
        items[name] = body
        text = f"saved {name}"
    elif action == "delete":
        del items[name]
        text = f"deleted {name}"
    else:
        raise ValueError("file action")
    return DesktopResult(text=text, files=fileset(items))


class BrowserAction(Model):
    """Operate one externally provisioned isolated, persistent browser."""

    action: Literal["goto", "snapshot", "click", "fill"]
    url: str = Field(max_length=1024)
    target: str = Field(default="", max_length=160)
    value: str = Field(default="", max_length=500)

    def validate_origin(self, origins):
        from urllib.parse import urlsplit

        url = urlsplit(self.url)
        if (
            url.scheme != "https"
            or not url.hostname
            or url.username is not None
            or url.password is not None
            or url.port not in (443, None)
            or "https://" + url.hostname not in origins
            or re.search(r"[\s\\?#\x00-\x1f]", self.url)
        ):
            raise Denied("unexpected page")
        if self.action in {"click", "fill"} and not self.target.strip():
            raise ValueError("expected visible label")

    async def perform(self, page, origins):
        """Playwright Page supplied by the operator. Browser egress isolation belongs to the operator."""
        self.validate_origin(origins)
        if self.action == "goto":
            await page.goto(self.url, wait_until="domcontentloaded", timeout=12000)
        if page.url != self.url:
            raise Denied("page changed")
        if self.action == "click":
            await page.get_by_text(self.target, exact=True).click(timeout=4000)
        if self.action == "fill":
            field = page.get_by_label(self.target, exact=True)
            if await field.get_attribute("type", timeout=3000) == "password":
                raise Denied("manual sign-in required")
            await field.fill(self.value, timeout=4000)
        if page.url != self.url:
            return "Page changed. Approve another snapshot to read it."
        text = await page.locator("body").inner_text(timeout=4000)
        if page.url != self.url:
            raise Denied("page changed")
        return text[:9000] or "(empty)"


class DockerSession:
    """Long-lived, per-owner offline container. The image must provide a writable /work volume."""

    def __init__(self, image, owner):
        self.image = DockerPython(image).image
        self.identity = digest("hyperbot-v1", owner, image)
        self.name = "hyperbot-" + self.identity[:32]

    def _limits(self):
        return (
            "--pull=never",
            "--label",
            "hyperbot.owner=" + self.identity,
            "--user=65534:65534",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--memory=512m",
            "--cpus=1",
            "--pids-limit=64",
            "--tmpfs=/tmp:rw,nosuid,nodev,size=32m",
            "--mount",
            "type=volume,src=" + self.name + ",dst=/work",
            "--workdir=/work",
            "--log-driver=none",
        )

    def launch(self):
        """Compatibility for Windows, where Harness cannot create a local Docker runner."""
        return (
            "run",
            "-d",
            "--name",
            self.name,
            "--network=none",
            *self._limits(),
            "--entrypoint=/bin/sh",
            self.image,
            "-c",
            "while :; do sleep 300; done",
        )

    async def _command(self, *args, script=b""):
        proc = await asyncio.create_subprocess_exec(
            "docker",
            *args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            limit=16384,
        )
        try:
            async with asyncio.timeout(20):
                if not proc.stdin or not proc.stdout:
                    raise Denied("docker pipe")
                proc.stdin.write(script)
                await proc.stdin.drain()
                proc.stdin.close()
                data = bytearray()
                while chunk := await proc.stdout.read(4096):
                    data.extend(chunk)
                    if len(data) > 12000:
                        raise Denied("session output limit")
                return await proc.wait(), data.decode("utf8", "replace").strip()
        finally:
            if proc.returncode is None:
                with suppress(ProcessLookupError):
                    proc.kill()
                await proc.wait()

    async def _native(self, operation, ref=None):
        from pydantic_ai_harness.docker_container import DockerContainerBackend

        backend = DockerContainerBackend(
            image=None if ref else self.image,
            ref=ref,
            allow_internet_access=False,
            working_dir="/work",
            docker_args=self._limits(),
            executable="docker",
        )
        async with asyncio.timeout(25):
            result = await backend.run(["/bin/sh", "-c", operation.payload], timeout=15)
        if len(result.stdout.encode()) > 12000:
            raise Denied("session output limit")
        return f"exit {result.exit_code}\n" + result.stdout.strip()[:11000]

    async def _find_session(self):
        # Resolve by trusted owner label only. Never use a ref supplied in a tool call.
        rc, text = await self._command(
            "ps",
            "--all",
            "--no-trunc",
            "--filter",
            "label=hyperbot.owner=" + self.identity,
            "--format",
            '{{.ID}} {{.Names}} {{.State}} {{.Label "ai.pydantic.workspace"}}',
        )
        if rc or len(text.splitlines()) > 1:
            raise Denied("ambiguous or unavailable session")
        return text

    async def execute(self, operation):
        from pydantic_ai.workspaces import WorkspaceRef

        if operation.kind != "session" or operation.runtime != self.image:
            raise Denied("session binding")
        text = await self._find_session()
        if not text and os.name == "posix":
            return await self._native(operation)
        if not text:
            rc, cid = await self._command(*self.launch())
            if rc:
                raise Denied("failed to provision isolated computer")
        else:
            cid, name, status, *labels = text.split()
            if not re.fullmatch("[0-9a-f]{64}", cid):
                raise Denied("unverified container")
            if labels == ["true"] and os.name == "posix":
                return await self._native(operation, WorkspaceRef(provider="docker", id=cid))
            if name != self.name and labels != ["true"]:
                raise Denied("wrong owner")
            if status != "running" and (await self._command("start", cid))[0]:
                raise Denied("could not restart session")
        if not re.fullmatch("[0-9a-f]{64}", cid):
            raise Denied("unverified container")
        rc, output = await self._command(
            "exec",
            "-i",
            "--user=65534:65534",
            "--workdir=/work",
            cid,
            "timeout",
            "15",
            "/bin/sh",
            "-s",
            script=operation.payload.encode(),
        )
        return f"exit {rc}\n" + output[:11000]
