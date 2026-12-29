"""Private, live-only storage for files unlinked while open on Linux."""

from __future__ import annotations

import errno
import os
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass, field, replace

from astra_live import MAX_IO
from filesystem import fail
from journal import PAGE, Edit


@dataclass
class Detached:
    edit: Edit
    # Logical page number -> (offset in the anonymous file, valid bytes).
    pages: dict[int, tuple[int, int]] = field(default_factory=dict)


class Unlinked:
    """Shared by all handles of each retired inode, under the drive lock.

    Clean ranges still point at the immutable revision. Only private pages use
    scratch, which cannot enter the publisher's journal or survive process exit.
    """

    def __init__(self, fs, budget=256 << 20):
        self.fs = fs
        self.capacity = budget // PAGE
        self.files = {}
        self.scratch = None
        self.free = []
        self.end = 0

    def __contains__(self, ino):
        return ino in self.files

    def close(self):
        self.files.clear()
        self._close_scratch()

    def _close_scratch(self):
        self.end = 0
        self.free.clear()
        if self.scratch is not None:
            stream, self.scratch = self.scratch, None
            stream.close()

    def _store(self, body):
        if len(body) > PAGE:
            fail(errno.EIO)
        if self.free:
            pos = self.free.pop()
        else:
            if self.end >= self.capacity:
                fail(errno.ENOSPC)
            pos = self.end * PAGE
            self.end += 1
        try:
            if self.scratch is None:
                self.scratch = tempfile.TemporaryFile(dir=self.fs.journal.folder, buffering=0)
            if os.pwrite(self.scratch.fileno(), body, pos) != len(body):
                fail(errno.EIO)
        except BaseException:
            self.free.append(pos)
            raise
        return pos, len(body)

    def _discard(self, pages):
        self.free.extend(pos for pos, _ in pages.values())
        if self.end == len(self.free):
            self._close_scratch()

    @contextmanager
    def retain(self, ino):
        # The namespace operation can forget the edit in its transaction.
        # Prepare a complete snapshot first, without fetching any remote data.
        self.fs.drain(ino)
        node = self.fs.nodes[ino]
        item = Detached(self.fs._edit(node))
        try:
            if node.edit:
                rows = self.fs.journal.db.execute(
                    "SELECT page,body FROM pieces WHERE file=?", (node.edit.key,)
                )
                for index, body in rows:
                    item.pages[index] = self._store(body)
            yield
        except BaseException:
            self._discard(item.pages)
            raise
        self.files[ino] = item

    def release(self, ino):
        self._discard(self.files.pop(ino).pages)

    def getattr(self, ino):
        edit = self.files[ino].edit
        return dict(kind="file", size=edit.size, mtime=edit.mtime, mode=edit.mode & 0o777)

    def read(self, ino, offset, count):
        if offset < 0 or not 0 <= count <= MAX_IO:
            fail(errno.EINVAL)
        item = self.files[ino]
        edit = item.edit
        end = min(edit.size, offset + count)
        if offset >= end:
            return b""
        out = bytearray(end - offset)
        cursor = offset
        while cursor < end:
            index, within = divmod(cursor, PAGE)
            stop = min(end, cursor + PAGE - within)
            if index in item.pages:
                pos, length = item.pages[index]
                size = max(0, min(length - within, stop - cursor))
                data = os.pread(self.scratch.fileno(), size, pos + within)
                if len(data) != size:
                    fail(errno.EIO)
            elif cursor < edit.keep:
                # Keep adjacent misses in a single bounded gateway request.
                while stop < end and stop // PAGE not in item.pages:
                    stop = min(end, stop + PAGE)
                data = self.fs.pages.part(edit.pin, edit.source, edit.original,
                                          cursor, min(stop, edit.keep))
            else:
                data = b""
            out[cursor - offset:cursor - offset + len(data)] = data
            cursor = stop
        return bytes(out)

    def write(self, ino, offset, data, *, sync=False):
        if offset < 0 or len(data) > MAX_IO:
            fail(errno.EINVAL)
        if not data:
            return 0
        end = offset + len(data)
        if end > self.fs.limit:
            fail(errno.EFBIG)
        item = self.files[ino]
        # Never overwrite the current slots in place. A short disk write or
        # failed fetch of a later page must leave the old view fully readable.
        staged = {}
        try:
            for index in range(offset // PAGE, (end - 1) // PAGE + 1):
                start = index * PAGE
                a, b = max(start, offset), min(start + PAGE, end)
                partial = a != start or b < min(start + PAGE, item.edit.size)
                old = self.read(ino, start, PAGE) if partial else b""
                body = (old[:a - start].ljust(a - start, b"\0")
                        + data[a - offset:b - offset] + old[b - start:])
                staged[index] = self._store(body)
            if sync:
                os.fsync(self.scratch.fileno())
        except BaseException:
            self._discard(staged)
            raise
        previous = {i: item.pages[i] for i in staged if i in item.pages}
        item.pages.update(staged)
        item.edit = replace(item.edit, size=max(item.edit.size, end), mtime=time.time_ns())
        self._discard(previous)
        return len(data)

    def setattr(self, ino, *, size=None, mode=None, mtime=None):
        item = self.files[ino]
        edit = item.edit
        if size is not None:
            if not 0 <= size <= self.fs.limit:
                fail(errno.EFBIG)
            index, tail = divmod(size, PAGE)
            removed = {i: item.pages.pop(i) for i in list(item.pages) if i * PAGE >= size}
            if tail and index in item.pages:
                pos, length = item.pages[index]
                item.pages[index] = pos, min(length, tail)
            self._discard(removed)
            edit = replace(edit, size=size, keep=min(size, edit.keep))
        item.edit = replace(edit, mode=mode & 0o777 if mode is not None else edit.mode,
                            mtime=time.time_ns() if mtime is None else mtime)

    def fsync(self, ino):
        if self.files[ino].pages:
            os.fsync(self.scratch.fileno())
