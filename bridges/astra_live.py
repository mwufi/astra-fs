"""Ordered Linux write combining above the shared drive's durable journal."""

from __future__ import annotations

import errno
import time
from dataclasses import dataclass, field, replace
from functools import wraps

from filesystem import FileSystem as Drive, fail, operation
from journal import MAX_RANGES, Edit

MAX_IO = 1 << 20


@dataclass
class Batch:
    """Ordered dirty bytes for one inode. Gaps refer to the journal or its pin."""

    ino: int
    base: Edit
    size: int
    mtime: int
    log: list[tuple[int, bytes]] = field(default_factory=list)
    buffered: int = 0

    def append(self, offset, data):
        # Allocate before exposing the record. Keep only immutable caller bytes.
        size = max(self.size, offset + len(data))
        buffered = self.buffered + len(data)
        mtime = time.time_ns()
        self.log.append((offset, bytes(data)))
        self.size, self.buffered, self.mtime = size, buffered, mtime

    def _part(self, first, end, records):
        # A later full replacement (including repeated hot writes) supersedes
        # every older record in this interval.
        pos, data = self.log[max(records)]
        if pos <= first and pos + len(data) >= end:
            return data[first - pos:end - pos]
        result = bytearray(end - first)
        for index in sorted(records):
            pos, data = self.log[index]
            a, b = max(pos, first), min(pos + len(data), end)
            result[a - first:b - first] = data[a - pos:b - pos]
        return bytes(result)

    def runs(self, start, stop):
        """Group connected intervals by offset, replay each in write order."""
        spans = sorted(
            (max(start, pos), min(stop, pos + len(data)), i)
            for i, (pos, data) in enumerate(self.log)
            if pos < stop and pos + len(data) > start
        )
        records = []
        first = end = 0
        for a, b, i in spans:
            if records and a > end:
                yield first, self._part(first, end, records)
                records.clear()
            if not records:
                first = a
            end = max(end, b)
            records.append(i)
        if records:
            yield first, self._part(first, end, records)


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

        batch = self._batch
        if sync or node.path in self.system:
            self.drain()
            return super().write(ino, offset, data)
        if batch and (batch.ino != ino or len(batch.log) >= MAX_RANGES
                      or batch.buffered + len(data) > MAX_IO):
            self.drain()
            batch = None
        if batch is None:
            batch = Batch(ino, self._edit(node), node.size, node.mtime)
        batch.append(offset, data)
        self._batch = batch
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
        for first, body in batch.runs(offset, end):
            if cursor < first:
                out += super().read(ino, cursor, first - cursor).ljust(first - cursor, b"\0")
            out += body
            cursor = first + len(body)
        if cursor < end:
            out += super().read(ino, cursor, end - cursor).ljust(end - cursor, b"\0")
        return bytes(out)

    @operation
    def drain(self, ino=None):
        batch = self._batch
        if not batch or ino is not None and batch.ino != ino:
            return
        node = self._node(batch.ino)
        # The sparse journal records only changed bytes and never needs the
        # gateway at a local barrier. Rollback leaves the complete log intact.
        edit = replace(batch.base, mtime=batch.mtime)
        with self.journal.db:
            for offset, data in batch.runs(0, batch.size):
                edit = self.journal.write(edit, offset, data, uploading=self.writing == edit.key)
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
