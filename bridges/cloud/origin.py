"""The data plane uses Blood's pinned reader and conditional batch writer.

The reference codec reads small descriptors and mutable heads without
launching an SDK process per request. The explicit reference-only mode is
for development on machines without the Linux binary.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import signal
import subprocess
import tempfile
import threading
import time
from collections import OrderedDict
from concurrent.futures import Future
from dataclasses import dataclass
from pathlib import Path

from bridges.mount import Engine, Snapshot, revision_id
from reference.driftfs.layout import check_path, encode
from reference.driftfs.repo import Repo
from reference.driftfs.store import Conflict, LocalStore, Missing
from store.s3_bridge import execute

ID = re.compile("[a-f0-9]{64}")
BRANCH = re.compile("[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


def content_id(entry):
    """Name the file's ordered chunks independently of placement or metadata."""
    digest = hashlib.sha256(b"astra-content-v1\x00")
    for chunk, size, *_ in entry["chunks"]:
        digest.update(bytes.fromhex(chunk))
        digest.update(size.to_bytes(8, "big"))
    return digest.hexdigest()


class Error(Exception):
    """A public error, safe for the client. Keep paths and diagnostics private."""

    def __init__(self, status, message, **headers):
        super().__init__(message)
        self.status = status
        self.headers = headers


def branch_name(name):
    if not isinstance(name, str) or not BRANCH.fullmatch(name) or ID.fullmatch(name):
        raise Error(400, "invalid branch")
    return name


def file_path(path):
    try:
        check_path(path)
        if (
            not path
            or len(path.encode()) > 4095
            or any(len(part.encode()) > 255 for part in path.split("/"))
        ):
            raise ValueError
    except (ValueError, UnicodeError):
        raise Error(400, "invalid relative path") from None
    return path


def check_message(message):
    if not isinstance(message, str) or "\x00" in message or len(message.encode()) > 4096:
        raise Error(400, "invalid commit message")


@dataclass(frozen=True)
class Upload:
    branch: str
    base: str
    path: str
    size: int
    sha256: str
    message: str

    @classmethod
    def parse(cls, fields):
        if set(fields) != cls.__annotations__.keys():
            raise Error(400, "expected branch, base, path, size, sha256 and message")
        spec = cls(**fields)
        branch_name(spec.branch)
        file_path(spec.path)
        if type(spec.size) is not int or not 0 <= spec.size < 1 << 63:
            raise Error(400, "invalid file size")
        if not all(isinstance(s, str) and ID.fullmatch(s) for s in (spec.base, spec.sha256)):
            raise Error(400, "expected a base commit and SHA-256")
        check_message(spec.message)
        return spec

    def receipt_message(self, upload_id):
        return self.message + "\n\nAstra-Upload: " + upload_id


@dataclass(frozen=True)
class NamespaceEdit:
    branch: str
    base: str
    message: str
    ops: list

    @classmethod
    def parse(cls, fields):
        if fields.keys() != cls.__annotations__.keys():
            raise Error(400, "expected branch, base, message and ops")
        spec = cls(**fields)
        branch_name(spec.branch)
        if not isinstance(spec.base, str) or not ID.fullmatch(spec.base):
            raise Error(400, "expected a base commit")
        check_message(spec.message)
        if re.search(r"\n\nAstra-Upload: [a-f0-9]{32}\Z", spec.message):
            raise Error(400, "reserved upload receipt")
        if not isinstance(spec.ops, list) or not 1 <= len(spec.ops) <= 256:
            raise Error(400, "expected 1 to 256 operations")
        for op in spec.ops:
            if not isinstance(op, dict) or op.get("op") not in (
                "mkdir",
                "chmod",
                "rename",
                "delete",
            ):
                raise Error(400, "unknown namespace operation")
            keys = {"op", "path"}
            file_path(op.get("path"))
            if op["op"] == "rename":
                keys.add("to")
                file_path(op.get("to"))
            if op["op"] == "chmod" or (op["op"] == "mkdir" and "mode" in op):
                keys.add("mode")
                if type(op.get("mode")) is not int or not 0 <= op["mode"] <= 0o777:
                    raise Error(400, "expected integer mode 0 through 511")
            if op.keys() != keys:
                raise Error(400, "unexpected operation fields")
        return spec

    def plan(self, base):
        """Preflight Blood's ordered edits and build the equivalent reference tree."""
        # A validated tree has a directory at each ancestor. Never resolve links or
        # modify a row in the shared pinned snapshot, even for an aborted batch.
        entries = base.copy()
        now = time.time_ns()

        def touch_parent(path):
            parent = path.rpartition("/")[0]
            row = entries.get(parent)
            if not row or row["kind"] != "dir":
                raise Error(409, "parent directory required")
            entries[parent] = dict(row, mtime=now)

        for op in self.ops:
            action, path = op["op"], op["path"]
            row = entries.get(path)
            if action == "mkdir":
                if row is not None:
                    raise Error(409, "path already exists")
                touch_parent(path)
                entries[path] = {"kind": "dir", "mode": op.get("mode", 0o755), "mtime": now}
                continue
            if not row or row["kind"] not in ("dir", "file"):
                raise Error(409, "expected an existing file or directory")
            if action == "chmod":
                entries[path] = dict(row, mode=op["mode"])
                continue
            touch_parent(path)
            prefix = path + "/"
            if action == "rename":
                target = op["to"]
                if target in entries or target.startswith(prefix):
                    raise Error(409, "invalid rename destination")
                touch_parent(target)
                if row["kind"] == "dir":
                    for child in [key for key in entries if key.startswith(prefix)]:
                        new_path = file_path(target + child[len(path) :])
                        entries[new_path] = entries.pop(child)
                entries[target] = row
            elif row["kind"] == "dir" and any(key.startswith(prefix) for key in entries):
                raise Error(409, "directory is not empty")
            del entries[path]
        return entries


class Native(Engine):
    """Bound execution time and do not forward user-controlled paths to logs."""

    def run(self, *args, stats=False):
        with subprocess.Popen(
            [*self.command(stats), *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        ) as child:
            try:
                out, _ = child.communicate(timeout=1200)
            except BaseException:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(child.pid, signal.SIGKILL)
                child.wait()
                raise
            if child.returncode == 3:
                raise Conflict()
            if child.returncode:
                raise OSError("native storage operation failed")
            return out


def _close(view):
    if isinstance(view, Snapshot):
        with contextlib.suppress(OSError):
            view.close()


class Origin:
    def __init__(self, store, binary=None, *, readers=4, stats=False):
        self.repo = Repo(store, workers=2)
        self.engine = Native(binary, store) if binary else None
        if self.engine and not stats:
            self.engine.reader_stderr = subprocess.DEVNULL
        self.stats = stats
        self.limit = readers
        self._views = OrderedDict()
        self._lock = threading.Lock()
        self._publishing = threading.BoundedSemaphore(2)

    def initialize(self):
        try:
            return self.repo.head("main")[0]
        except Missing:
            with tempfile.TemporaryDirectory() as empty:
                if self.engine:
                    return revision_id(self.engine.run("push", "--", empty))
                return self.repo.push("main", empty).id

    def branches(self):
        if self.engine:
            return json.loads(self.engine.run("branches"))
        store = self.repo.io.store
        if isinstance(store, LocalStore):
            refs = store.root / "refs"
            if not refs.exists():
                return []
            return sorted(
                p.name
                for p in refs.iterdir()
                if BRANCH.fullmatch(p.name)
                and not ID.fullmatch(p.name)
                and not p.is_symlink()
                and p.is_file()
            )
        return sorted(execute(store, "list", "refs", "", "", b"").decode().splitlines())

    def resolve(self, ref):
        if not ID.fullmatch(ref):
            branch_name(ref)
        return self.repo.snapshot(ref).id

    def log(self, ref, limit):
        tip = self.resolve(ref)
        results = []
        for _ in range(limit):
            desc = self.repo.snapshot(tip).commit
            results.append({k: desc[k] for k in ("message", "parents", "time_ns")} | {"id": tip})
            if not desc["parents"]:
                break
            tip = desc["parents"][0]
        return results

    def fork(self, base, branch):
        if not isinstance(base, str) or not ID.fullmatch(base):
            raise Error(400, "expected a base commit")
        branch_name(branch)
        if self.engine:
            self.resolve(base)
            return revision_id(self.engine.run("fork", "--", base, branch))
        return self.repo.fork(base, branch)

    def _open_view(self, pin):
        if self.engine:
            try:
                return Snapshot(self.engine, pin, stats=self.stats)
            except OSError:
                # Translate a missing commit to 404 without requiring a
                # duplicate descriptor GET before every native reader.
                self.repo.snapshot(pin)
                raise
        view = self.repo.snapshot(pin)
        _ = view.entries
        return view

    @contextlib.contextmanager
    def view(self, ref):
        """Resolve mutable refs anew. Coalesce cold opens only for the same pin."""
        pin = ref if ID.fullmatch(ref) else self.repo.head(branch_name(ref))[0]
        retired = None
        with self._lock:
            opening = pin not in self._views
            if opening:
                if len(self._views) >= self.limit:
                    idle = next((k for k, (_, n) in self._views.items() if n == 0), None)
                    if idle is None:
                        raise Error(503, "all snapshot readers busy", **{"Retry-After": "1"})
                    retired = self._views.pop(idle)[0].result()
                self._views[pin] = (Future(), 0)
            future, n = self._views[pin]
            self._views[pin] = (future, n + 1)
            self._views.move_to_end(pin)
        try:
            if opening:
                try:
                    if retired is not None:
                        _close(retired)
                    future.set_result(self._open_view(pin))
                except BaseException as exc:
                    future.set_exception(exc)
                    raise
            yield future.result()
        finally:
            with self._lock:
                remaining = self._views[pin][1] - 1
                if remaining == 0 and future.exception() is not None:
                    del self._views[pin]
                else:
                    self._views[pin] = (future, remaining)

    def close(self):
        with self._lock:
            for future, _ in self._views.values():
                _close(future.result())
            self._views.clear()

    def tree(self, ref):
        with self.view(ref) as view:
            entries = [
                {
                    "path": path,
                    **{k: info[k] for k in ("kind", "mode", "mtime", "size") if k in info},
                    **({"content_id": content_id(info)} if info["kind"] == "file" else {}),
                }
                for path, info in view.entries.items()
                if path
            ]
            return {"commit": view.id, "entries": entries}

    def plan(self, spec, actor):
        if self.repo.head(spec.branch)[0] != spec.base:
            raise Conflict()
        ops = []
        with self.view(spec.base) as view:
            parts = spec.path.split("/")
            for n in range(1, len(parts)):
                parent = "/".join(parts[:n])
                entry = view.entries.get(parent)
                if entry is None:
                    if not actor.can_write(spec.branch, parent):
                        raise Error(403, "an ancestor is outside the write grant")
                    ops.append({"op": "mkdir", "path": parent})
                elif entry["kind"] != "dir":
                    raise Error(409, "a parent is not a directory")
            if view.entries.get(spec.path, {}).get("kind", "file") != "file":
                raise Error(409, "target is not a regular file")
        ops.append({"op": "put", "path": spec.path, "source": "data"})
        return ops

    def recover(self, spec, upload_id, data, *, cancelling=False):
        """Check for a publication that outlived its receipt, including a lost CAS ACK."""
        tip = self.repo.head(spec.branch)[0]
        if tip == spec.base:
            return None
        for _ in range(64):
            candidate = self.repo.snapshot(tip)
            desc = candidate.commit
            if desc["parents"] == [spec.base]:
                # A competing direct child won this conditional write. A
                # retry must fail, but the owner may discard the losing stage.
                # Never treat a mismatch within our own receipt as a loss.
                if cancelling and desc["message"] != spec.receipt_message(upload_id):
                    return None
                if desc["message"] == spec.receipt_message(upload_id):
                    entry = candidate.entry(spec.path)
                    if entry.get("kind") == "file" and entry["size"] == spec.size:
                        with data.open("rb") as stream:
                            if all(
                                hashlib.sha256(stream.read(n)).hexdigest() == digest
                                for digest, n, *_ in entry["chunks"]
                            ):
                                return tip
                break
            if not desc["parents"] or desc["parents"][0] == spec.base:
                break
            tip = desc["parents"][0]
        raise Conflict()

    @contextlib.contextmanager
    def _publication(self):
        if not self._publishing.acquire(blocking=False):
            raise Error(503, "publication busy", **{"Retry-After": "2"})
        try:
            yield
        finally:
            self._publishing.release()

    def _native_apply(self, spec, ops, message, directory):
        path = directory / "apply.json"
        path.write_bytes(encode({"v": 1, "ops": ops}))
        return revision_id(
            self.engine.run(
                "apply", "--base", spec.base, "-b", spec.branch, "-m", message, "--", str(path)
            )
        )

    def apply(self, spec, actor):
        for op in spec.ops:
            if not actor.can_write(spec.branch, op["path"]) or (
                "to" in op and not actor.can_write(spec.branch, op["to"])
            ):
                raise Error(403, "operation outside write grant")
        with self._publication():
            if self.repo.head(spec.branch)[0] != spec.base:
                raise Conflict()
            with self.view(spec.base) as view:
                entries = spec.plan(view.entries)
            if self.engine:
                with tempfile.TemporaryDirectory(prefix="astra-apply-") as private:
                    return self._native_apply(spec, spec.ops, spec.message, Path(private))
            return self.repo.publish(spec.branch, spec.base, entries, {}, spec.message).id

    def publish(self, spec, actor, upload_id, data):
        with self._publication():
            ops = self.plan(spec, actor)
            message = spec.receipt_message(upload_id)
            if self.engine:
                return self._native_apply(spec, ops, message, data.parent)
            entries = self.repo.snapshot(spec.base).entries.copy()
            for op in ops[:-1]:
                entries[op["path"]] = {"kind": "dir", "mode": 0o755, "mtime": time.time_ns()}
            entries[spec.path] = {
                "kind": "file",
                "size": spec.size,
                "mtime": data.stat().st_mtime_ns,
                "mode": entries.get(spec.path, {}).get("mode", 0o644),
            }
            return self.repo.publish(spec.branch, spec.base, entries, {spec.path: data}, message).id
