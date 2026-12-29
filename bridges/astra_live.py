"""Ordered Linux write combining above the shared drive's durable journal."""

from __future__ import annotations

import errno
import time
from dataclasses import dataclass, replace
from functools import wraps

from filesystem import FileSystem as Drive, fail, operation
from journal import MAX_RANGES, PAGE, Edit

MAX_IO = 1 << 20


def merged(spans):
    """Union half-open intervals after applying the writes in request order."""
    intervals = iter(sorted(spans))
    first, end = next(intervals)
    for a, b in intervals:
        if a > end:
            yield first, end
            first, end = a, b
        else:
            end = max(end, b)
    yield first, end


@dataclass(frozen=True)
class Batch:
    ino: int
    base: Edit
    size: int
    mtime: int
    pages: dict[int, bytes]
    spans: tuple[tuple[int, int], ...]

    def runs(self):
        for first, end in merged((p, p + PAGE) for p in self.pages):
            yield first, min(end, self.size)

    def part(self, start, end):
        out = bytearray(end - start)
        for pos in range(start - start % PAGE, end, PAGE):
            page = self.pages[pos]
            a, b = max(start, pos), min(end, pos + len(page))
            if a < b:
                out[a - start:b - start] = page[a - pos:b - pos]
        return bytes(out)


def after_writes(method):
    @wraps(method)
    def call(self, *args, **kwargs):
        with self.lock:
            self.drain()
            return method(self, *args, **kwargs)
    return call


class FileSystem(Drive):
    """One bounded batch per mount, serialized with namespace changes by lock."""

    _batch: Batch | None = None
    _closing = False

    @operation
    def write(self, ino, offset, data, *, sync=False):
        if self._closing:
            fail(errno.ESTALE)
        node = self._node(ino)
        self._check(node.path)
        if node.kind != "file":
            fail(errno.EISDIR)
        if offset < 0 or len(data) > MAX_IO:
            fail(errno.EINVAL)
        if not data:
            return 0
        end = offset + len(data)
        if end > self.limit:
            fail(errno.EFBIG)

        positions = range(offset - offset % PAGE, end, PAGE)
        batch = self._batch
        if sync or len(positions) * PAGE > MAX_IO or node.path in self.system:
            self.drain()
            return super().write(ino, offset, data)
        if batch and (batch.ino != ino or len(batch.spans) >= MAX_RANGES
                      or len(batch.pages.keys() | set(positions)) * PAGE > MAX_IO):
            self.drain()
            batch = None
        if batch is None:
            batch = Batch(ino, self._edit(node), node.size, node.mtime, {}, ())

        # Stage the complete replacement before exposing any part of a request.
        # Partial pages need their pinned bytes now, never at an offline fsync.
        pages = batch.pages.copy()
        for pos in positions:
            a, b = max(offset, pos), min(end, pos + PAGE)
            page = pages.get(pos)
            if page is None:
                partial = a != pos or b < min(node.size, pos + PAGE)
                page = super().read(ino, pos, PAGE) if partial and pos < node.size else b""
            pages[pos] = (page[:a - pos].ljust(a - pos, b"\0")
                          + data[a - offset:b - offset] + page[b - pos:])
        self._batch = Batch(ino, batch.base, max(batch.size, end), time.time_ns(),
                            pages, batch.spans + ((offset, end),))
        self.changed.set()
        return len(data)

    @operation
    def getattr(self, ino):
        row = super().getattr(ino)
        if self._batch and self._batch.ino == ino:
            row.update(size=self._batch.size, mtime=self._batch.mtime)
        return row

    @operation
    def read(self, ino, offset, count):
        batch = self._batch
        if not batch or batch.ino != ino:
            return super().read(ino, offset, count)
        if offset < 0 or not 0 <= count <= MAX_IO:
            fail(errno.EINVAL)
        end = min(offset + count, batch.size)
        if offset >= end:
            return b""
        out = bytearray()
        cursor = offset
        for first, stop in batch.runs():
            a, b = max(first, offset), min(stop, end)
            if a >= b:
                continue
            if cursor < a:
                out += super().read(ino, cursor, a - cursor).ljust(a - cursor, b"\0")
            out += batch.part(a, b)
            cursor = b
        if cursor < end:
            out += super().read(ino, cursor, end - cursor).ljust(end - cursor, b"\0")
        return bytes(out)

    @operation
    def drain(self, ino=None):
        batch = self._batch
        if not batch or ino is not None and batch.ino != ino:
            return
        node = self._node(batch.ino)
        old = edit = batch.base
        # All pages and their exact patch hints commit together. On failure the
        # old journal and the entire in-memory batch remain available for retry.
        with self.journal.db:
            for start, end in batch.runs():
                edit = self.journal.write(self.pages, edit, start, batch.part(start, end))
            spans = merged(batch.spans) if edit.size == edit.keep == edit.original else (None,)
            first_write = node.edit is None
            for span in spans:
                edit = replace(edit, version=edit.version + 1, mtime=batch.mtime)
                self.journal.advance(old, edit, written=span, first_write=first_write)
                first_write = False
                old = edit
        self._mark(node, edit)
        self._batch = None

    fsync = after_writes(Drive.fsync)
    setattr = after_writes(Drive.setattr)
    create = after_writes(Drive.create)
    remove = after_writes(Drive.remove)
    rename = after_writes(Drive.rename)

    # Both network calls drop the inode lock. Include writes made during the
    # round trip before resolving a conflict or retiring a frozen generation.
    _restore = after_writes(Drive._restore)
    _acknowledge = after_writes(Drive._acknowledge)

    def refresh(self):
        self.drain()
        super().refresh()
        # An unchanged head skips _restore. Include writes that arrived while
        # polling it before synchronize chooses a generation to publish.
        self.drain()

    def status(self):
        with self.lock:
            result = super().status()
            if self._batch and self._node(self._batch.ino).edit is None:
                result["pending"] += 1
            return result

    def close(self):
        with self.lock:
            if not self.closed:
                self.drain()
                # Drive.close takes sync_lock first. Do not admit a fresh
                # batch while waiting for an in-flight publication to end.
                self._closing = True
        super().close()
