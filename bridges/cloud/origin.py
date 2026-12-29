"""The data plane uses Blood's pinned reader and conditional batch writer.

The reference codec reads small descriptors and mutable heads, and writes
sparse file patches in both modes. The explicit reference-only mode is for
development on machines without the Linux binary.
"""

from __future__ import annotations

import base64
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
from bisect import bisect_right
from collections import OrderedDict
from concurrent.futures import Future
from dataclasses import dataclass
from pathlib import Path

from bridges.mount import (
    MAX_SMALL_FILES, Engine, Snapshot, UnsupportedSmallLayout, VerifiedFrames, revision_id,
)
from reference.driftfs.cache import Corrupt, digest
from reference.driftfs.layout import FRAME, MAX_PAGE, Packer, check_path, check_target, encode, key
from reference.driftfs.repo import Repo
from reference.driftfs.store import Conflict, LocalStore, Missing
from store.s3_bridge import execute

ID = re.compile("[a-f0-9]{64}")
BRANCH = re.compile("[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
PATCH_MAX = 4 << 20
PATCH_READ_MAX = 64 << 20
# Each promoted frame adds under 100 bytes to the decoded v1 index. Allow
# up to 1 GiB of frame locators per file before reverting to whole chunks.
PATCH_FRAME_LIMIT = (1 << 30) // FRAME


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


def check_edit(branch, base, message):
    branch_name(branch)
    if not isinstance(base, str) or not ID.fullmatch(base):
        raise Error(400, "expected a base commit")
    check_message(message)
    if re.search(r"\n\nAstra-Upload: [a-f0-9]{32}\Z", message):
        raise Error(400, "reserved upload receipt")


def check_file_metadata(fields):
    if "mode" in fields and (type(fields["mode"]) is not int or not 0 <= fields["mode"] <= 0o777):
        raise Error(400, "expected permission bits from 0 through 511")
    if "mtime" in fields and (
        "mode" not in fields or type(fields["mtime"]) is not int or not -(1 << 63) <= fields["mtime"] < 1 << 63
    ):
        raise Error(400, "an explicit mtime requires mode and a signed nanosecond timestamp")


@dataclass(frozen=True)
class Upload:
    branch: str
    base: str
    path: str
    size: int
    sha256: str
    message: str
    move_from: str | None = None
    mode: int | None = None
    mtime: int | None = None

    @classmethod
    def parse(cls, fields):
        if fields.keys() | {"move_from", "mode", "mtime"} != cls.__annotations__.keys():
            raise Error(400, "expected branch, base, path, size, sha256, message and optional move_from, mode, mtime")
        spec = cls(**fields)
        branch_name(spec.branch)
        file_path(spec.path)
        if "move_from" in fields:
            file_path(spec.move_from)
        check_file_metadata(fields)
        if type(spec.size) is not int or not 0 <= spec.size < 1 << 63:
            raise Error(400, "invalid file size")
        if not all(isinstance(s, str) and ID.fullmatch(s) for s in (spec.base, spec.sha256)):
            raise Error(400, "expected a base commit and SHA-256")
        check_message(spec.message)
        return spec

    def authorize(self, actor):
        if not actor.can_write(self.branch, self.path) or (
            self.move_from is not None and not actor.can_write(self.branch, self.move_from)
        ):
            raise Error(403, "write outside grant")

    def echo(self):
        fields = {} if self.move_from is None else {"move_from": self.move_from, "path": self.path}
        if self.mode is not None:
            fields.update(path=self.path, mode=self.mode)
            if self.mtime is not None:
                fields["mtime"] = self.mtime
        return fields

    def receipt_message(self, upload_id):
        return self.message + "\n\nAstra-Upload: " + upload_id


def link_target(path, target, scope=None, *, moved=False):
    """Check a stored target lexically, without opening anything on the host."""
    try:
        check_target(target, path)
        if len(target.encode()) > 4095:
            raise ValueError
    except (ValueError, UnicodeError):
        raise Error(409 if moved else 400, "unsafe link target at this path") from None
    if scope:
        # A link at the grant root would redirect the entire subtree. Count
        # parent hops from the grant so a move cannot point into a sibling.
        try:
            if not path.startswith(scope + "/"):
                raise ValueError
            check_target(target, path[len(scope) + 1 :])
        except ValueError:
            raise Error(403, "link target outside write grant") from None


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
        check_edit(spec.branch, spec.base, spec.message)
        if not isinstance(spec.ops, list) or not 1 <= len(spec.ops) <= 256:
            raise Error(400, "expected 1 to 256 operations")
        for op in spec.ops:
            if not isinstance(op, dict) or op.get("op") not in (
                "mkdir",
                "symlink",
                "chmod",
                "timestamp",
                "rename",
                "delete",
            ):
                raise Error(400, "unknown namespace operation")
            keys = {"op", "path"}
            file_path(op.get("path"))
            if op["op"] == "symlink":
                keys.add("target")
                link_target(op["path"], op.get("target"))
            if op["op"] == "rename":
                keys.add("to")
                file_path(op.get("to"))
            if op["op"] == "timestamp":
                keys.add("mtime")
                if type(op.get("mtime")) is not int or not -(1 << 63) <= op["mtime"] < 1 << 63:
                    raise Error(400, "expected signed 64-bit mtime in nanoseconds")
            if op["op"] == "chmod" or (op["op"] == "mkdir" and "mode" in op):
                keys.add("mode")
                if type(op.get("mode")) is not int or not 0 <= op["mode"] <= 0o777:
                    raise Error(400, "expected integer mode 0 through 511")
            if op.keys() != keys:
                raise Error(400, "unexpected operation fields")
        return spec

    def plan(self, base, scope=None):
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
            if action in ("mkdir", "symlink"):
                if row is not None:
                    raise Error(409, "path already exists")
                touch_parent(path)
                if action == "symlink":
                    link_target(path, op["target"], scope)
                    entries[path] = {"kind": "link", "mode": 0o777, "mtime": now, "target": op["target"]}
                else:
                    entries[path] = {"kind": "dir", "mode": op.get("mode", 0o755), "mtime": now}
                continue
            if not row or row["kind"] not in ("dir", "file", "link"):
                raise Error(409, "expected an existing path")
            if action == "chmod":
                if row["kind"] == "link":
                    raise Error(409, "cannot change link permissions")
                entries[path] = dict(row, mode=op["mode"])
                continue
            if action == "timestamp":
                if row["kind"] == "link":
                    raise Error(409, "cannot change link timestamps")
                entries[path] = dict(row, mtime=op["mtime"])
                continue
            touch_parent(path)
            prefix = path + "/"
            if action == "rename":
                target = op["to"]
                if target in entries or target.startswith(prefix):
                    raise Error(409, "invalid rename destination")
                touch_parent(target)
                if row["kind"] == "dir":
                    for child in [name for name in entries if name.startswith(prefix)]:
                        new_path = file_path(target + child[len(path) :])
                        if entries[child]["kind"] == "link":
                            link_target(new_path, entries[child]["target"], scope, moved=True)
                        entries[new_path] = entries.pop(child)
                elif row["kind"] == "link":
                    link_target(target, row["target"], scope, moved=True)
                entries[target] = row
            elif row["kind"] == "dir" and any(name.startswith(prefix) for name in entries):
                raise Error(409, "directory is not empty")
            del entries[path]
        return entries


@dataclass(frozen=True)
class Patch:
    """A bounded overlay on one exact file. Only the base supplies object addresses."""

    branch: str
    base: str
    path: str
    size: int
    message: str
    keep: int
    parts: tuple[tuple[int, bytes], ...]
    mode: int | None = None
    mtime: int | None = None

    @classmethod
    def parse(cls, fields):
        if fields.keys() | {"mode", "mtime"} != cls.__annotations__.keys():
            raise Error(400, "expected branch, base, path, size, message, keep, parts and optional mode, mtime")
        check_edit(fields["branch"], fields["base"], fields["message"])
        file_path(fields["path"])
        check_file_metadata(fields)
        size, keep = fields["size"], fields["keep"]
        if type(size) is not int or type(keep) is not int or not 0 <= keep <= size < 1 << 63:
            raise Error(400, "invalid patch lengths")
        if size - keep > PATCH_MAX:
            raise Error(413, "new suffix exceeds patch limit")
        if not isinstance(fields["parts"], list) or len(fields["parts"]) > 256:
            raise Error(400, "expected an array of up to 256 parts")
        parts = []
        previous = total = 0
        for part in fields["parts"]:
            if not isinstance(part, dict) or part.keys() != {"offset", "data"}:
                raise Error(400, "expected offset and data")
            offset, payload = part["offset"], part["data"]
            if type(offset) is not int or not previous <= offset < size:
                raise Error(400, "expected ordered nonoverlapping parts inside the file")
            if not isinstance(payload, str) or not payload:
                raise Error(400, "expected nonempty base64 data")
            try:
                data = base64.b64decode(payload, validate=True)
            except ValueError:
                raise Error(400, "invalid base64 data") from None
            total += len(data)
            if total > PATCH_MAX:
                raise Error(413, "decoded data exceeds patch limit")
            if base64.b64encode(data).decode("ascii") != payload:
                raise Error(400, "noncanonical base64 data")
            previous = offset + len(data)
            if previous > size:
                raise Error(400, "part extends past the new file size")
            parts.append((offset, data))
        return cls(**(fields | {"parts": tuple(parts)}))

    def plan(self, entry):
        """Bound the complete read set before writing any packs, even for tiny sparse edits."""
        if self.keep > entry["size"]:
            raise Error(400, "cannot preserve bytes past the original file")
        if not self.parts and self.keep == self.size == entry["size"]:
            raise Error(400, "empty patch")
        ends = [offset + len(data) for offset, data in self.parts]
        chunks, edits, splits = [], [], []
        budget = _frame_budget(entry)

        def span(start, n, regrow):
            end = start + n if regrow else min(start + n, self.keep)
            # Consolidate tiny appends so repeated writes don't add a locator per byte.
            if end == self.keep and end - start < FRAME:
                end = self.size
            first = bisect_right(ends, start)
            if end > self.keep or end < start + n or (
                first < len(self.parts) and self.parts[first][0] < end
            ):
                return (start, end, first)
            return None

        start = touched = 0
        for loc in entry["chunks"]:
            if start >= self.keep:
                break
            _, n, pack, off, total, frames = loc
            # If the zero-filled suffix ends at this same chunk boundary,
            # verify it frame by frame too. Identical regrowth can reuse it.
            regrow = self.keep < self.size == start + n
            edit = span(start, n, regrow)
            if edit is None:
                chunks.append(loc)
                start += n
                continue
            # Charge the original chunks, irrespective of the cheaper physical plan.
            touched += n
            if touched > PATCH_READ_MAX:
                raise Error(413, "patch touches too many source bytes")
            if n == total and loc[0] != pack:
                raise Corrupt("inconsistent whole-pack locator")

            # v1 has no hash of an arbitrary run of untouched frames. Each
            # retained frame can stand alone using the pinned digest and offset.
            if frames and len(frames) <= budget:
                pieces = []
                for j, h in enumerate(frames):
                    pos = start + j * FRAME
                    if pos >= self.keep and not regrow:
                        break
                    size = min(FRAME, n - j * FRAME)
                    unit = [h, size, pack, off + j * FRAME, total, []]
                    pieces.append((unit, span(pos, size, regrow)))
                # Keep a single locator and verify both levels on dense edits.
                if len(pieces) < len(frames) or any(part is None for _, part in pieces):
                    begin = len(chunks)
                    for unit, part in pieces:
                        if part is not None:
                            edits.append((len(chunks), *part))
                        chunks.append(unit)
                    budget -= len(pieces)
                    if len(pieces) == len(frames):
                        splits.append((begin, len(chunks), loc))
                    last_edit = pieces[-1][1]
                    start = last_edit[1] if last_edit else min(start + n, self.keep)
                    continue
            edits.append((len(chunks), *edit))
            chunks.append(loc)
            start = edit[1]
        if start < self.size:
            edits.append((len(chunks), start, self.size, bisect_right(ends, start)))
            chunks.append(None)
        return chunks, edits, splits

    def rewrite(self, repo, entry):
        chunks, edits, splits = self.plan(entry)
        gets = puts = read = written = 0

        def submit(name, data):
            nonlocal written, puts
            repo.io.put(name, data)
            puts += 1
            written += len(data)

        # Unchanged locators come from a verified pinned index. Only deduplicate
        # fresh writes against this request, never against unverified parent data.
        packer = Packer({}, submit)
        changed = set()
        for run in _runs(chunks, edits):
            first_index = run[0][0]
            raw = memoryview(b"")
            if chunks[first_index] is not None:
                raw = _read_run(repo, chunks[first_index : first_index + len(run)])
                gets += 1
                read += len(raw)
            cursor = 0
            for index, start, end, first in run:
                loc = chunks[index]
                size = loc[1] if loc else 0
                original = raw[cursor : cursor + size]
                cursor += size
                kept = max(0, min(self.keep, end) - start)
                data = bytearray(end - start)
                data[:kept] = original[:kept]
                for offset, payload in self.parts[first:]:
                    if offset >= end:
                        break
                    lo, hi = max(start, offset), min(end, offset + len(payload))
                    data[lo - start : hi - start] = memoryview(payload)[lo - offset : hi - offset]
                if original != data:
                    changed.add(index)
                    chunks[index] = packer.add(data)
        packer.flush()
        # A byte-identical edit must preserve the old chunk sequence/content_id,
        # even when a different chunk in the same request really did change.
        for begin, end, loc in reversed(splits):
            if changed.isdisjoint(range(begin, end)):
                chunks[begin:end] = [loc]
        result = dict(entry, chunks=chunks, size=self.size,
                      mode=entry["mode"] if self.mode is None else self.mode,
                      mtime=time.time_ns() if self.mtime is None else self.mtime)
        # Count only this patch's pack operations. A process-wide delta would
        # also pick up concurrent range reads and unrelated uploads.
        return result, {
            "patch_read_bytes": read,
            "patch_write_bytes": written,
            "patch_pack_gets": gets,
            "patch_pack_puts": puts,
        }


def _frame_budget(entry):
    """Limit fragmentation across patches and leave space on the v1 page."""
    locs = entry["chunks"]
    slots = PATCH_FRAME_LIMIT - sum(loc[1] <= FRAME for loc in locs)
    # At most 166 bytes per locator plus 67 per frame hash. Reserve room
    # for a path (including JSON escapes), attributes and a new 4 MiB suffix.
    used = 166 * len(locs) + 67 * sum(len(loc[5]) for loc in locs)
    return min(slots, (MAX_PAGE - used - (64 << 10)) // 100)


def _runs(chunks, edits):
    """Read physically adjacent edits in one request, never bridging gaps."""
    run = []
    for edit in edits:
        i = edit[0]
        if run:
            prev, loc = chunks[run[-1][0]], chunks[i]
            if (
                i != run[-1][0] + 1
                or loc is None
                or loc[2] != prev[2]
                or loc[3] != prev[3] + prev[1]
            ):
                yield run
                run = []
        run.append(edit)
    if run:
        yield run


def _read_run(repo, locs):
    """Bypass caches and authenticate every source unit, even on full overwrite."""
    _, _, pack, offset, total, _ = locs[0]
    size = sum(loc[1] for loc in locs)
    try:
        raw = memoryview(repo.io.get(key("packs", pack), offset, size))
    except (Missing, EOFError):
        raise Corrupt("missing or short patch input") from None
    if len(raw) != size:
        raise Corrupt("invalid patch input length")
    for chunk, n, _, pos, length, frames in locs:
        block = raw[pos - offset : pos - offset + n]
        if length != total or digest(block) != chunk:
            raise Corrupt("invalid patch input")
        for i, expected in enumerate(frames):
            if digest(block[i * FRAME : (i + 1) * FRAME]) != expected:
                raise Corrupt("invalid patch frame")
    return raw


@dataclass
class PatchReceipt:
    """One optional native result, scoped to a single HTTP request."""

    native: dict | None = None


def _patch_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate native patch field")
    return fields


class Native(Engine):
    """Bound execution time and do not forward user-controlled paths to logs."""

    def run(self, *args, stats=False, receipt=False):
        env = None
        if args[0] == "patch":
            # Older engines ignore the opt-in and return the original report.
            # Never change the gateway environment or retry a publication.
            env = os.environ.copy()
            env["DRIFT_PATCH_RECEIPT"] = "1" if receipt else "0"
        with subprocess.Popen(
            [*self.command(stats), *args],
            env=env,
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
    def __init__(self, store, binary=None, *, readers=4, stats=False, batch_small=False):
        if batch_small and not binary:
            raise ValueError("batch reads require a native engine")
        self.batch_small = batch_small
        self.repo = Repo(store, workers=2)
        self.engine = Native(binary, store) if binary else None
        if self.engine and not stats:
            self.engine.reader_stderr = subprocess.DEVNULL
        self.stats = stats
        self.limit = readers
        self._views = OrderedDict()
        self._frames = VerifiedFrames()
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
        return self.head_info(ref)["commit"]

    def head_info(self, ref):
        if not ID.fullmatch(ref):
            branch_name(ref)
        snapshot = self.repo.snapshot(ref)
        return {"commit": snapshot.id, "parents": snapshot.commit["parents"]}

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
                return Snapshot(self.engine, pin, stats=self.stats, frames=self._frames,
                                batch_small=self.batch_small)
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
            self._frames.clear()

    def read_small(self, fields, *, report_layout=False):
        if not self.batch_small:
            raise Error(404, "unknown operation")
        if fields.keys() != {"commit", "paths"}:
            raise Error(400, "expected commit and paths")
        pin, paths = fields["commit"], fields["paths"]
        if not isinstance(pin, str) or not ID.fullmatch(pin):
            raise Error(400, "expected a pinned commit")
        if not isinstance(paths, list) or not paths:
            raise Error(400, "expected a nonempty list of paths")
        if len(paths) > MAX_SMALL_FILES:
            raise Error(413, "too many files")
        if len({file_path(path) for path in paths}) != len(paths):
            raise Error(400, "duplicate path")
        with self.view(pin) as view:
            try:
                return view.read_small(paths, report_layout=report_layout)
            except UnsupportedSmallLayout:
                raise Error(422, "unsupported_small_layout", **{
                    "X-Astra-Commit": pin,
                    "X-Astra-Request-SHA256": hashlib.sha256(encode(fields)).hexdigest(),
                }) from None
            except FileNotFoundError:
                raise Error(404, "file unavailable") from None
            except OverflowError:
                raise Error(413, "batch exceeds size limits") from None
            except ValueError:
                raise Error(400, "expected nonempty single-chunk files") from None

    def tree(self, ref):
        with self.view(ref) as view:
            entries = [
                {
                    "path": path,
                    **{k: info[k] for k in ("kind", "mode", "mtime", "size") if k in info},
                    **({"content_id": content_id(info)} if info["kind"] == "file" else {}),
                    **({"target": info["target"]} if info["kind"] == "link" else {}),
                }
                for path, info in view.entries.items()
                if path
            ]
            return {"commit": view.id, "entries": entries}

    def plan(self, spec, actor):
        spec.authorize(actor)
        if self.repo.head(spec.branch)[0] != spec.base:
            raise Conflict()
        ops = []
        with self.view(spec.base) as view:
            if spec.move_from is not None:
                if view.entries.get(spec.move_from, {}).get("kind") != "file":
                    raise Error(409, "move requires an existing regular file")
                if spec.path in view.entries:
                    raise Error(409, "move destination already exists")
                parent = spec.path.rpartition("/")[0]
                if view.entries.get(parent, {}).get("kind") != "dir":
                    raise Error(409, "move requires an existing parent directory")
                return [
                    {"op": "rename", "path": spec.move_from, "to": spec.path},
                    {"op": "replace", "path": spec.path, "source": "data"},
                ]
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
        def lookup(snapshot, path):
            try:
                return snapshot.entry(path)
            except Missing:
                # A missing storage object is not evidence the old path disappeared.
                raise Corrupt("missing receipt metadata") from None
            except FileNotFoundError:
                return {}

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
                    if spec.move_from is not None and lookup(candidate, spec.move_from):
                        raise Conflict()
                    entry = lookup(candidate, spec.path)
                    if spec.mode is not None and entry.get("mode") != spec.mode:
                        raise Conflict()
                    if spec.mtime is not None and entry.get("mtime") != spec.mtime:
                        raise Conflict()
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
                entries = spec.plan(view.entries, actor.subtree)
            if self.engine:
                with tempfile.TemporaryDirectory(prefix="astra-apply-") as private:
                    return self._native_apply(spec, spec.ops, spec.message, Path(private))
            return self.repo.publish(spec.branch, spec.base, entries, {}, spec.message).id

    def patch(self, spec, actor, max_file, *, receipt=None):
        if not actor.can_write(spec.branch, spec.path):
            raise Error(403, "patch outside write grant")
        if spec.size > max_file:
            raise Error(413, "file exceeds the configured upload limit")
        with self._publication():
            if self.engine:
                import struct

                # Send only the bounded patch payload. Blood opens the exact
                # base page, verifies the ranges and performs the conditional write.
                with tempfile.TemporaryDirectory(prefix="astra-patch-") as private:
                    path = Path(private) / "patch"
                    with path.open("xb") as fp:
                        # A distinct magic makes older writers reject metadata
                        # before CAS. Never retry an uncertain save as PATCH/1.
                        magic = b"PATCH/1\n" if spec.mode is None else b"PATCH/2\n"
                        fp.write(struct.pack("<8sQQQ", magic, spec.size, spec.keep, len(spec.parts)))
                        if spec.mode is not None:
                            fp.write(struct.pack("<QQq", spec.mode, int(spec.mtime is not None), spec.mtime or 0))
                        for offset, data in spec.parts:
                            fp.write(struct.pack("<QQ", offset, len(data)))
                            fp.write(data)
                    try:
                        raw = self.engine.run(
                            "patch", "--base", spec.base, "-b", spec.branch, "-m", spec.message,
                            "--", spec.path, str(path), receipt=receipt is not None,
                        )
                    except Conflict:
                        # Distinguish a missing branch without a second head
                        # lookup on every successful native publication.
                        self.repo.head(spec.branch)
                        raise
                    except OSError:
                        # Native diagnostics stay private. Classify input errors
                        # against the original pin only. Never retry publication,
                        # including after a lost acknowledgment.
                        try:
                            original = self.repo.snapshot(spec.base).entry(spec.path)
                        except Missing:
                            raise Corrupt("missing patch metadata") from None
                        except FileNotFoundError:
                            original = None
                        if not original or original["kind"] != "file":
                            raise Error(409, "expected an existing file") from None
                        spec.plan(original)
                        raise
                try:
                    if len(raw) > 1024:
                        raise ValueError
                    report = json.loads(raw, object_pairs_hook=_patch_fields)
                    if (receipt is not None and isinstance(report, dict)
                            and report.keys() == {"report", "receipt"}):
                        if not isinstance(report["receipt"], dict):
                            raise ValueError
                        receipt.native = report["receipt"]
                        report = report["report"]
                    fields = {
                        "patch_read_bytes", "patch_write_bytes", "patch_pack_gets", "patch_pack_puts",
                    }
                    if not isinstance(report, dict) or report.keys() != fields | {"commit"}:
                        raise ValueError
                    commit = report.pop("commit")
                    if not isinstance(commit, str) or not ID.fullmatch(commit) or commit == spec.base:
                        raise ValueError
                    if any(type(n) is not int or not 0 <= n < 1 << 64 for n in report.values()):
                        raise ValueError
                except ValueError:
                    raise OSError("invalid native patch result") from None
                return commit, report
            if self.repo.head(spec.branch)[0] != spec.base:
                raise Conflict()
            with self.view(spec.base) as view:
                entries = view.entries.copy()
            original = entries.get(spec.path)
            if not original or original["kind"] != "file":
                raise Error(409, "expected an existing file")
            entries[spec.path], pack_cost = spec.rewrite(self.repo, original)
            # Both reader implementations consume the v1 locators directly.
            # publish() checks the base again and compares the ref atomically.
            commit = self.repo.publish(spec.branch, spec.base, entries, {}, spec.message).id
            return commit, pack_cost

    def patch_receipt(self, spec, commit, native=None):
        """Verify a writer receipt or resolve the legacy report by immutable ID."""
        if native is None:
            saved = self.repo.snapshot(commit)
            if saved.commit["parents"] != [spec.base] or saved.commit["message"] != spec.message:
                raise Corrupt("inconsistent patch commit")
            row = saved.entry(spec.path)
            if row["kind"] != "file" or row["size"] != spec.size:
                raise Corrupt("inconsistent patch target")
            content = content_id(row)
        else:
            row = native
            if (row.keys() != {"v", "mode", "mtime", "content_id", "binding"}
                    or type(row["v"]) is not int or row["v"] != 1
                    or type(row["mode"]) is not int or not 0 <= row["mode"] <= 0o777
                    or type(row["mtime"]) is not int or not -(1 << 63) <= row["mtime"] < 1 << 63
                    or not isinstance(row["content_id"], str) or not ID.fullmatch(row["content_id"])):
                raise Corrupt("invalid native patch metadata")
            content = row["content_id"]
        if ((spec.mode is not None and row["mode"] != spec.mode)
                or (spec.mtime is not None and row["mtime"] != spec.mtime)):
            raise Corrupt("patch receipt did not preserve the requested metadata")
        checks = [(offset, len(data), digest(data)) for offset, data in spec.parts]
        binding = [1, spec.branch, spec.base, commit, spec.message, spec.path, spec.keep,
                   spec.size, row["mode"], row["mtime"], content, checks]
        checksum = digest(encode(binding))
        if native is not None and native["binding"] != checksum:
            raise Corrupt("inconsistent native patch receipt")
        return {"v": 1, "mtime": row["mtime"], "content_id": content, "binding": checksum}

    def publish(self, spec, actor, upload_id, data):
        with self._publication():
            ops = self.plan(spec, actor)
            message = spec.receipt_message(upload_id)
            if self.engine:
                # The final put/replace and any explicit timestamp belong to
                # the same Blood apply and therefore the same conditional ref.
                if spec.mode is not None:
                    ops[-1]["mode"] = spec.mode
                if spec.mtime is not None:
                    ops.append({"op": "timestamp", "path": spec.path, "mtime": spec.mtime})
                return self._native_apply(spec, ops, message, data.parent)
            base = self.repo.snapshot(spec.base).entries
            if spec.move_from is not None:
                entries = NamespaceEdit(spec.branch, spec.base, spec.message, ops[:-1]).plan(base)
            else:
                entries = base.copy()
                for op in ops[:-1]:
                    entries[op["path"]] = {"kind": "dir", "mode": 0o755, "mtime": time.time_ns()}
            entries[spec.path] = {
                "kind": "file",
                "size": spec.size,
                "mtime": data.stat().st_mtime_ns if spec.mtime is None else spec.mtime,
                "mode": entries.get(spec.path, {}).get("mode", 0o644) if spec.mode is None else spec.mode,
            }
            return self.repo.publish(spec.branch, spec.base, entries, {spec.path: data}, message).id
