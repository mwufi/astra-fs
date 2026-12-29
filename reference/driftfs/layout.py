"""v1 format. Only refs change in place. See docs/FORMAT.md for the invariants."""

from __future__ import annotations

import json
import os
import stat
import zlib
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

from .cache import Corrupt, check_id, digest
from .chunk import MAX_SIZE, chunks

PACK = 4 << 20
FRAME = 128 << 10
MAX_PAGE = 64 << 20


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def key(kind, object_id):
    return f"{kind}/{check_id(object_id)[:2]}/{object_id}"


def check_path(path):
    if (
        not isinstance(path, str)
        or "\0" in path
        or (path and any(p in ("", ".", "..") for p in path.split("/")))
    ):
        raise ValueError(f"unsafe relative path: {path!r}")
    return path


def check_target(target, path=None):
    """Parent steps are safe only before traversing any possibly linked name."""
    if not isinstance(target, str) or not target or target.startswith("/") or "\0" in target:
        raise ValueError(f"unsafe symlink target: {target!r}")
    parents = check_path(path).count("/") if path is not None else 0
    for part in target.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if not parents:
                raise ValueError(f"unsafe symlink target: {target!r}")
            parents -= 1
        else:
            parents = 0
    return target


def check_entry(path, entry):
    check_path(path)
    if not (
        type(entry.get("mode")) is int
        and 0 <= entry["mode"] <= 0o777
        and type(entry.get("mtime")) is int
    ):
        raise Corrupt(f"invalid metadata: {path!r}")
    if entry["kind"] == "link":
        check_target(entry["target"], path)
    elif entry["kind"] == "file":
        length = 0
        for chunk_id, n, pack, off, total, frames in entry["chunks"]:
            check_id(chunk_id)
            check_id(pack)
            if not (
                all(type(x) is int for x in (n, off, total))
                and 0 < n <= MAX_SIZE
                and 0 <= off < off + n <= total <= MAX_SIZE
            ):
                raise Corrupt("invalid pack span")
            if len(frames) != ((n + FRAME - 1) // FRAME if n > FRAME else 0):
                raise Corrupt("incorrect frame count")
            for h in frames:
                check_id(h)
            length += n
        if type(entry["size"]) is not int or length != entry["size"]:
            raise Corrupt("incorrect file size")
    elif entry["kind"] != "dir":
        raise Corrupt(f"invalid type: {path!r}")


def check_tree(entries):
    if entries.get("", {}).get("kind") != "dir":
        raise Corrupt("tree must include its root")
    for name, entry in entries.items():
        check_entry(name, entry)
        if entries.get(name.rpartition("/")[0], {}).get("kind") != "dir":
            raise Corrupt(f"missing parent or nondirectory ancestor: {name!r}")


def pages(entries):
    """Path-determined page breaks resynchronize after inserts and removals."""
    page = []
    for path in sorted(entries):
        page.append((path, entries[path]))
        if len(page) >= 1024 or digest(os.fsencode(path)).endswith("00"):
            yield from _compress(page)
            page = []
    if page:
        yield from _compress(page)


def _compress(page):
    raw = encode(page)
    if len(raw) > MAX_PAGE:
        if len(page) == 1:
            raise ValueError("single file index exceeds v1 page size")
        mid = len(page) // 2
        yield from _compress(page[:mid])
        yield from _compress(page[mid:])
    else:
        # Frame locators repeat long pack IDs around high-entropy hex digests.
        # Filter short matches on these pages, retaining the usual encoding
        # (and page reuse) for ordinary Gear chunks and small-file trees.
        if any(sum(c[1] == FRAME for c in e.get("chunks", ())) >= 2 for _, e in page):
            encoder = zlib.compressobj(level=4, strategy=zlib.Z_FILTERED)
            data = encoder.compress(raw) + encoder.flush()
        else:
            data = zlib.compress(raw, 1)
        yield [page[0][0], digest(data)], data


def decode_page(data):
    dz = zlib.decompressobj()
    raw = dz.decompress(data, MAX_PAGE + 1)
    if len(raw) > MAX_PAGE or not dz.eof or dz.unused_data:
        raise Corrupt("invalid metadata page")
    rows = json.loads(raw)
    if not rows:
        raise Corrupt("empty metadata page")
    result = {}
    prev = None
    for path, entry in rows:
        check_entry(path, entry)
        if prev is not None and prev >= path:
            raise Corrupt("unsorted metadata page")
        result[path] = entry
        prev = path
    return result


@contextmanager
def uploads(io, workers):
    """Bound pending payloads. No ref can advance until all futures succeeded."""
    with ThreadPoolExecutor(workers) as pool:
        pending = deque()

        def submit(name, data):
            if len(pending) >= workers:
                pending.popleft().result()
            pending.append(pool.submit(io.put, name, data))

        yield submit
        for task in pending:
            task.result()


class Packer:
    """Dedup within this ingest and against all chunks in its immediate base."""

    def __init__(self, previous, submit):
        self.known = {c[0]: c for e in previous.values() for c in e.get("chunks", ())}
        self.submit = submit
        self.buffer = bytearray()
        self.pending = []

    def add(self, data):
        h = digest(data)
        if h in self.known:
            return self.known[h]
        if self.buffer and len(self.buffer) + len(data) > PACK:
            self.flush()
        frames = []
        if len(data) > FRAME:
            frames = [digest(data[i : i + FRAME]) for i in range(0, len(data), FRAME)]
        locator = [h, len(data), None, len(self.buffer), None, frames]
        self.known[h] = locator
        self.pending.append(locator)
        self.buffer.extend(data)
        if len(self.buffer) >= PACK:
            self.flush()
        return locator

    def flush(self):
        if not self.pending:
            return
        data = bytes(self.buffer)
        pack = digest(data)
        for locator in self.pending:
            locator[2], locator[4] = pack, len(data)
        self.submit(key("packs", pack), data)
        self.buffer.clear()
        self.pending.clear()

    def file(self, path, *, fd=None, expected=None):
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(path, flags, dir_fd=fd), "rb") as fp:
            before = os.fstat(fp.fileno())
            if not stat.S_ISREG(before.st_mode):
                raise ValueError(f"not a regular file: {path}")
            if expected is not None and _identity(before) != _identity(expected):
                raise OSError(f"file changed before capture: {path}")
            parts = [self.add(block) for block in chunks(fp)]
            if _identity(before) != _identity(os.fstat(fp.fileno())):
                raise OSError(f"file changed during capture: {path}")
        return {"size": before.st_size, "chunks": parts}


def _identity(s):
    return (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)


def scan(root: Path, packer):
    """Take a quiescent source tree, including dotfiles. Never follow a symlink."""

    def fail(exc):
        raise exc

    def attrs(s):
        return {"mode": s.st_mode & 0o777, "mtime": s.st_mtime_ns}

    entries = {}
    for folder, dirs, files, fd in os.fwalk(root, onerror=fail, follow_symlinks=False):
        path = Path(folder).relative_to(root).as_posix()
        path = "" if path == "." else path
        dirs.sort()
        entries[path] = dict(kind="dir", **attrs(os.fstat(fd)))
        for name in sorted(dirs + files):
            rel = f"{path}/{name}" if path else name
            s = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISLNK(s.st_mode):
                target = check_target(os.readlink(name, dir_fd=fd), rel)
                entries[rel] = dict(kind="link", target=target, **attrs(s))
            elif stat.S_ISREG(s.st_mode):
                content = packer.file(name, fd=fd, expected=s)
                entries[rel] = dict(kind="file", **attrs(s), **content)
            elif not stat.S_ISDIR(s.st_mode):
                raise ValueError(f"unsupported special file: {rel}")
    return entries
