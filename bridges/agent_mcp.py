"""Serve one operator-selected Astra FS branch through MCP over stdio."""

import argparse
import asyncio
import base64
import binascii
import contextlib
import json
import os
import re
import signal
import sys
import tempfile
from collections import deque
from pathlib import Path
from typing import Annotated, Literal

from mcp import stdio_server, types
from mcp.server import Server
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, ValidationError

ID = re.compile("[0-9a-f]{64}")
BRANCH = re.compile("[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}")
MAX_READ = 64 * 1024
MAX_BATCH = 256 * 1024
MAX_PAGE = 64 * 1024
Commit = Annotated[str, Field(pattern="^[0-9a-f]{64}$")]
Mode = Annotated[int, Field(ge=0, le=511)]


def relative(value):
    if (
        "\0" in value
        or len(value.encode()) > 4095
        or any(part in ("", ".", "..") or len(part.encode()) > 255 for part in value.split("/"))
    ):
        raise ValueError("expected a relative workspace path")
    return value


WorkspacePath = Annotated[str, Field(min_length=1, max_length=4095), AfterValidator(relative)]


class Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class Head(Arguments):
    """Get the branch head and pinned revision. Set refresh=true to move the pin to the head."""

    refresh: bool = False


class AtRevision(Arguments):
    revision: Commit | None = None


class Page(AtRevision):
    limit: int = Field(default=50, ge=1, le=128)
    after: str | None = Field(default=None, max_length=4095)


class ListDirectory(Page):
    """List immediate children of a directory. Use the returned revision and next_after for more."""

    path: WorkspacePath | Literal[""] = ""


class Diff(Page):
    """Compare two observed revisions, returning paths marked A (added), D (deleted) or M (modified)."""

    base: Commit


class Stat(AtRevision):
    """Read type, mode, time, size or link target for one workspace entry, without following links."""

    path: WorkspacePath | Literal[""]


class Read(AtRevision):
    """Read a verified byte range. UTF-8 slices that split a character are returned as base64."""

    path: WorkspacePath
    offset: int = Field(default=0, ge=0, le=(1 << 63) - 1)
    length: int = Field(default=8192, ge=1, le=MAX_READ)
    encoding: Literal["utf8", "base64"] = "utf8"


class Edit(Arguments):
    path: WorkspacePath


class File(Edit):
    op: Literal["put", "create", "replace"]
    text: str | None = Field(default=None, max_length=MAX_BATCH)
    base64: str | None = Field(default=None, max_length=4 * ((MAX_BATCH + 2) // 3))
    mode: Mode | None = None


class Directory(Edit):
    op: Literal["mkdir"]
    mode: Mode | None = None


class Delete(Edit):
    op: Literal["delete"]


class Rename(Edit):
    op: Literal["rename"]
    to: WorkspacePath


class Chmod(Edit):
    op: Literal["chmod"]
    mode: Mode


class Symlink(Edit):
    op: Literal["symlink"]
    target: WorkspacePath


Operation = Annotated[
    File | Directory | Delete | Rename | Chmod | Symlink, Field(discriminator="op")
]


class Apply(Arguments):
    """Publish ordered changes atomically. Supply text or base64 for each file. Review conflicts before retrying."""

    expected_base: Commit
    ops: list[Operation] = Field(min_length=1, max_length=64)
    message: str = Field(default="agent changes", max_length=512)

    def stage(self, directory, workspace_path):
        if "\0" in self.message:
            raise Failure("invalid_message")
        ops = []
        remaining = MAX_BATCH
        for i, change in enumerate(self.ops):
            op = change.model_dump(exclude_none=True, exclude={"text", "base64"})
            # Only workspace operands take the prefix. A link target stays
            # relative to its parent and may never contain a parent component.
            op["path"] = workspace_path(change.path)
            if isinstance(change, Rename):
                op["to"] = workspace_path(change.to)
            if isinstance(change, File):
                if (change.text is None) == (change.base64 is None):
                    raise Failure("supply_exactly_one_of_text_or_base64")
                try:
                    data = (
                        change.text.encode()
                        if change.text is not None
                        else base64.b64decode(change.base64, validate=True)
                    )
                except (binascii.Error, ValueError):
                    raise Failure("invalid_encoding") from None
                remaining -= len(data)
                if remaining < 0:
                    raise Failure("batch_too_large")
                # Never interpret tool arguments as paths on the server.
                op["source"] = f"payload-{i}"
                (directory / op["source"]).write_bytes(data)
            ops.append(op)
        manifest = directory / "batch.json"
        body = json.dumps({"v": 1, "ops": ops}, ensure_ascii=False).encode()
        if len(body) > 1 << 20:
            raise Failure("batch_too_large")
        manifest.write_bytes(body)
        return manifest


class Failure(Exception):
    """Only fixed, non-sensitive codes cross the tool boundary."""


class Workspace:
    def __init__(self, binary, store, branch, writable, subtree=None):
        self.cli = [binary, "--store", store]
        self.branch = branch
        self.writable = writable
        self.subtree = "" if subtree is None else relative(subtree)
        self.pin = None
        self.seen = deque(maxlen=64)
        self.env = os.environ.copy()
        for name in (
            "DRIFT_STORE",
            "DRIFT_CACHE",
            "DRIFT_CACHE_BYTES",
            "DRIFT_BIN",
            "PYTHONHOME",
            "PYTHONPATH",
        ):
            self.env.pop(name, None)
        self.env["DRIFT_S3_BRIDGE"] = str(
            Path(__file__).resolve().parents[1] / "store/s3_bridge.py"
        )
        self.env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + os.defpath

    async def run(self, *args, cap=128, line_handler=None):
        proc = await asyncio.create_subprocess_exec(
            *self.cli,
            *args,
            env=self.env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True,
        )

        async def receive():
            body = bytearray()
            if line_handler:
                async for line in proc.stdout:
                    line_handler(line)
            else:
                while block := await proc.stdout.read(65536):
                    if len(body) + len(block) > cap:
                        raise Failure("result_too_large")
                    body.extend(block)
            code = await proc.wait()
            if code:
                raise Failure("conflict" if code == 3 else "command_failed")
            return bytes(body)

        try:
            return await asyncio.wait_for(receive(), timeout=60)
        finally:
            if proc.returncode is None:
                # Stop any SDK worker in this command's private process group too.
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                await proc.communicate()

    def workspace_path(self, path):
        if not self.subtree:
            return path
        if not path:
            return self.subtree
        combined = self.subtree + "/" + path
        if len(combined.encode()) > 4095:
            raise Failure("path_too_long")
        return combined

    def virtual_path(self, path):
        if not self.subtree:
            return path
        if path == self.subtree:
            return ""
        prefix = self.subtree + "/"
        return path[len(prefix) :] if path.startswith(prefix) else None

    async def admit(self, commit):
        if not ID.fullmatch(commit):
            raise Failure("invalid_commit")
        if commit in self.seen:
            return commit
        if self.subtree:
            # The native listing validates the complete parent chain. Point
            # lookup alone cannot establish that all ancestors are directories.
            found = False

            def check_root(line):
                nonlocal found
                if not found and line.startswith(b"dir "):
                    found = json.loads(line.split(b" ", 2)[2]) == self.subtree

            await self.run("ls", commit, line_handler=check_root)
            if not found:
                raise Failure("subtree_unavailable")
        self.seen.append(commit)
        return commit

    async def observe(self, *args):
        return await self.admit((await self.run(*args)).strip().decode("ascii"))

    def allowed(self, revision):
        if revision is None or revision == self.pin:
            return self.pin
        if revision not in self.seen:
            raise Failure("unknown_revision")
        return revision

    async def page(self, request, revision):
        entries = []
        remaining = MAX_PAGE
        more = False
        directory = isinstance(request, ListDirectory)
        found = False
        if directory:
            args = ["ls", revision]
        else:
            args = ["diff", self.allowed(request.base), revision]

        def collect(line):
            nonlocal found, more, remaining
            if more:
                return
            if directory:
                kind, size, raw = line.split(b" ", 2)
                path = self.virtual_path(json.loads(raw))
                if path is None:
                    return
                if path == request.path:
                    found = kind == b"dir"
                    return
                if not path or path.rpartition("/")[0] != request.path:
                    return
                item = {"path": path, "kind": kind.decode(), "size": int(size)}
            else:
                op, raw = line.split(b" ", 1)
                path = self.virtual_path(json.loads(raw))
                if path is None:
                    return
                item = {"path": path, "op": op.decode()}
            if request.after is not None and path <= request.after:
                return
            # Two bytes per item also cover the JSON brackets and separators.
            remaining -= len(json.dumps(item).encode()) + 2
            if len(entries) >= request.limit or remaining < 0:
                if not entries:
                    raise Failure("result_too_large")
                more = True
                return
            entries.append(item)

        await self.run(*args, line_handler=collect)
        if directory and not found:
            raise Failure("not_a_directory")
        return {
            "revision": revision,
            "entries": entries,
            "next_after": entries[-1]["path"] if more else None,
        }

    async def apply(self, request):
        if not self.writable:
            raise Failure("read_only")
        if self.subtree:
            self.allowed(request.expected_base)
        with tempfile.TemporaryDirectory(prefix="astra-batch-") as tmp:
            manifest = request.stage(Path(tmp), self.workspace_path)
            try:
                self.pin = await self.observe(
                    "apply",
                    "--base",
                    request.expected_base,
                    "-b",
                    self.branch,
                    "-m",
                    request.message,
                    "--",
                    str(manifest),
                )
            except (Failure, TimeoutError, OSError) as exc:
                head = None
                with contextlib.suppress(Failure, TimeoutError, OSError):
                    head = await self.observe("head", self.branch)
                conflict = isinstance(exc, Failure) and str(exc) == "conflict"
                return {
                    "error": "conflict" if conflict else "apply_failed_check_head",
                    "expected_base": request.expected_base,
                    "head": head,
                    "pinned": self.pin,
                }
        return {"revision": self.pin, "parent": request.expected_base}

    async def execute(self, request):
        if isinstance(request, Head):
            head = await self.observe("head", self.branch)
            if request.refresh:
                self.pin = head
            return {
                "branch": self.branch,
                "pinned": self.pin,
                "head": head,
                "writable": self.writable,
            }
        if isinstance(request, Apply):
            return await self.apply(request)
        revision = self.allowed(request.revision)
        if isinstance(request, Page):
            return await self.page(request, revision)
        path = self.workspace_path(request.path)
        if isinstance(request, Stat):
            raw = await self.run("stat", "--", revision, path, cap=2 << 20)
            attrs = json.loads(raw)[path]
            attrs.pop("chunks", None)
            if len(json.dumps(attrs)) > MAX_PAGE:
                raise Failure("result_too_large")
            return dict(revision=revision, path=request.path, **attrs)
        raw = await self.run(
            "cat",
            "--offset",
            str(request.offset),
            "--length",
            str(request.length + 1),
            "--",
            revision,
            path,
            cap=request.length + 1,
        )
        chunk = raw[: request.length]
        encoding = request.encoding
        if encoding == "utf8":
            try:
                data = chunk.decode()
            except UnicodeDecodeError:
                encoding = "base64"
        if encoding == "base64":
            data = base64.b64encode(chunk).decode()
        return {
            "revision": revision,
            "encoding": encoding,
            "data": data,
            "offset": request.offset,
            "next_offset": request.offset + len(chunk),
            "eof": len(raw) <= request.length,
        }


async def serve(workspace):
    tools = {
        "astra_head": Head,
        "astra_list": ListDirectory,
        "astra_stat": Stat,
        "astra_read": Read,
        "astra_diff": Diff,
    }
    if workspace.writable:
        tools["astra_apply"] = Apply
    lock = asyncio.Lock()

    async def list_tools(_ctx, _params):
        return types.ListToolsResult(
            tools=[
                types.Tool(
                    name=name,
                    description=model.__doc__,
                    input_schema=model.model_json_schema(),
                    annotations=types.ToolAnnotations(
                        read_only_hint=model is not Apply, destructive_hint=model is Apply
                    ),
                )
                for name, model in tools.items()
            ]
        )

    async def call_tool(_ctx, params):
        try:
            if params.name not in tools:
                raise Failure("unknown_tool")
            request = tools[params.name].model_validate(params.arguments or {})
            async with lock:
                result = await workspace.execute(request)
        except Failure as exc:
            result = {"error": str(exc)}
        except ValidationError:
            result = {"error": "invalid_arguments"}
        except (OSError, TimeoutError, ValueError, KeyError):
            result = {"error": "operation_failed"}
        result["ok"] = "error" not in result
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=json.dumps(result, ensure_ascii=False))],
            structured_content=result,
            is_error=not result["ok"],
        )

    server = Server(
        "astra-fs",
        on_list_tools=list_tools,
        on_call_tool=call_tool,
        instructions=(
            "Use astra_head first. Paths are relative to the root returned by astra_list. "
            "Reads default to the pin. Only session-observed revisions are readable."
        ),
    )
    async with stdio_server() as (reader, writer):
        await server.run(reader, writer, server.create_initialization_options())


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin", required=True)
    parser.add_argument("--store", required=True)
    parser.add_argument("--branch", required=True)
    parser.add_argument("--subtree", help="expose only this existing workspace directory")
    parser.add_argument("--writable", action="store_true")
    parser.add_argument("--fork-from", help="create a fresh writable branch at startup")
    args = parser.parse_args()
    if not BRANCH.fullmatch(args.branch) or ID.fullmatch(args.branch):
        parser.error("expected a branch name")
    if args.fork_from is not None and (not args.writable or not BRANCH.fullmatch(args.fork_from)):
        parser.error("--fork-from requires --writable and a source revision")
    os.umask(0o077)
    try:
        workspace = Workspace(
            Path(args.bin).resolve(strict=True),
            args.store,
            args.branch,
            args.writable,
            args.subtree,
        )
        if args.fork_from:
            source = args.fork_from
            if workspace.subtree:
                # Preflight the exact commit before creating a persistent ref.
                source = (
                    await workspace.admit(source)
                    if ID.fullmatch(source)
                    else await workspace.observe("head", source)
                )
            workspace.pin = await workspace.observe("fork", "--", source, args.branch)
        else:
            workspace.pin = await workspace.observe("head", args.branch)
    except (Failure, OSError, TimeoutError, ValueError):
        parser.error(
            "cannot open or create the configured workspace. Check the branch and subtree."
        )
    await serve(workspace)


if __name__ == "__main__":
    asyncio.run(main())
