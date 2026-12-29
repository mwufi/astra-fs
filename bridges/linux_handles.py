"""Private, live-only storage for files unlinked while open on Linux."""

from __future__ import annotations

import ctypes
import errno
import os
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from itertools import groupby

from astra_live import MAX_IO, Batch
from filesystem import fail
from journal import PAGE, Edit, _pieces


class FuseRequests:
    """Identify libfuse's internal renames without reserving user filenames.

    With hard_remove, Linux fstat on an unlinked fd can fail inside libfuse
    before getattr is called. By default libfuse probes a temporary name and
    calls rename(old, temporary) for BOTH unlink and rename-over. Only the
    former should remove the old name. Observe the opcode on the existing
    single-threaded session, leaving all request bytes untouched.
    """

    # Linux fuse.h opcodes. The receive callback handles one request.
    GETATTR, SETATTR, UNLINK, RENAME, RELEASE, DESTROY, RENAME2, STATX = 3, 4, 10, 12, 18, 38, 45, 52

    def __init__(self):
        self.opcode = 0
        self.probe = None
        self.aliases = {}

    def install(self, lib):
        if not hasattr(lib, "fuse_session_custom_io"):
            return False
        pointer = ctypes.c_void_p
        lib.fuse_get_session.argtypes = [pointer]
        lib.fuse_get_session.restype = pointer
        lib.fuse_session_fd.argtypes = [pointer]
        lib.fuse_session_custom_io.argtypes = [pointer, pointer, ctypes.c_int]
        session = lib.fuse_get_session(lib.fuse_get_context().contents.fuse)
        fd = lib.fuse_session_fd(session)
        libc = ctypes.CDLL(None, use_errno=True)
        libc.read.argtypes = [ctypes.c_int, pointer, ctypes.c_size_t]
        libc.read.restype = ctypes.c_ssize_t
        libc.writev.argtypes = [ctypes.c_int, pointer, ctypes.c_int]
        libc.writev.restype = ctypes.c_ssize_t
        read = ctypes.CFUNCTYPE(ctypes.c_ssize_t, *libc.read.argtypes, pointer, use_errno=True)
        writev = ctypes.CFUNCTYPE(ctypes.c_ssize_t, *libc.writev.argtypes, pointer, use_errno=True)

        class CustomIO(ctypes.Structure):
            _fields_ = [("writev", writev), ("read", read), ("splice_receive", pointer),
                        ("splice_send", pointer), ("clone_fd", pointer)]

        @read
        def receive(fd, buf, size, userdata):
            count = libc.read(fd, buf, size)
            # fuse_in_header starts with uint32_t len, opcode.
            self.opcode = ctypes.c_uint32.from_address(buf + 4).value if count >= 8 else 0
            self.probe = None
            return count

        @writev
        def send(fd, iov, count, userdata):
            return libc.writev(fd, iov, count)

        # Retain both callbacks for the session. No splice or fd cloning.
        self.io = CustomIO(send, receive)
        return lib.fuse_session_custom_io(session, ctypes.byref(self.io), fd) == 0


@dataclass
class Detached:
    edit: Edit
    # Each slot packs only dirty bytes. Gaps between its absolute file ranges
    # still refer to the immutable pin or a zero-filled extension.
    pages: dict[int, tuple[int, list[tuple[int, int]]]] = field(default_factory=dict)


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

    def _store(self, runs):
        spans = []
        body = bytearray()
        for start, data in runs:
            if spans and start == spans[-1][1]:
                spans[-1] = spans[-1][0], start + len(data)
            else:
                spans.append((start, start + len(data)))
            body.extend(data)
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
        return pos, spans

    def _discard(self, pages):
        self.free.extend(pos for pos, _ in pages.values())
        if self.end == len(self.free):
            self._close_scratch()

    @contextmanager
    def retain(self, ino):
        # The namespace operation can forget the edit in its transaction.
        # Prepare a complete snapshot first, without fetching any remote data.
        self.fs.drain()
        node = self.fs.nodes[ino]
        item = Detached(self.fs._edit(node))
        try:
            if node.edit:
                # Both legacy pages and sparse SQL extents are page-contained.
                rows = _pieces(self.fs.journal.db, node.edit, 0, node.edit.size)
                for index, runs in groupby(rows, lambda row: row[0] // PAGE):
                    item.pages[index] = self._store(runs)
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

    def _dirty(self, item, offset, end):
        for index in range(offset // PAGE, (end - 1) // PAGE + 1):
            if index not in item.pages:
                continue
            pos, spans = item.pages[index]
            for first, stop in spans:
                a, b = max(first, offset), min(stop, end)
                if a < b:
                    data = os.pread(self.scratch.fileno(), b - a, pos + a - first)
                    if len(data) != b - a:
                        fail(errno.EIO)
                    yield a, data
                pos += stop - first

    def read(self, ino, offset, count):
        if offset < 0 or not 0 <= count <= MAX_IO:
            fail(errno.EINVAL)
        item = self.files[ino]
        edit = item.edit
        end = min(edit.size, offset + count)
        if offset >= end:
            return b""
        out = bytearray(end - offset)

        def original(first, stop):
            stop = min(stop, edit.keep)
            if first < stop:
                out[first - offset:stop - offset] = self.fs.pages.part(
                    edit.pin, edit.source, edit.original, first, stop
                )

        cursor = offset
        for start, data in self._dirty(item, offset, end):
            original(cursor, start)
            cursor = start + len(data)
            out[start - offset:cursor - offset] = data
        original(cursor, end)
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
        # Use the live combiner to overlay writes on private ranges only.
        # Never fetch clean bytes or modify the old slots before success.
        staged = {}
        try:
            for index in range(offset // PAGE, (end - 1) // PAGE + 1):
                start = index * PAGE
                a, b = max(start, offset), min(start + PAGE, end)
                batch = Batch(ino, item.edit, item.edit.size, item.edit.mtime)
                if a != start or b != start + PAGE:
                    for pos, old in self._dirty(item, start, start + PAGE):
                        batch.append(pos, old)
                batch.append(a, data[a - offset:b - offset])
                staged[index] = self._store(batch.runs(start, start + PAGE))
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
            if size < 0:
                fail(errno.EINVAL)
            if size > self.fs.limit:
                fail(errno.EFBIG)
            index, tail = divmod(size, PAGE)
            removed = {i: item.pages.pop(i) for i in list(item.pages) if i * PAGE >= size}
            if tail and index in item.pages:
                pos, spans = item.pages[index]
                kept = [(a, min(b, size)) for a, b in spans if a < size]
                if kept:
                    item.pages[index] = pos, kept
                else:
                    removed[index] = item.pages.pop(index)
            self._discard(removed)
            edit = replace(edit, size=size, keep=min(size, edit.keep))
        if mtime is None:
            mtime = time.time_ns() if size is not None else edit.mtime
        item.edit = replace(edit, mode=mode & 0o777 if mode is not None else edit.mode, mtime=mtime)

    def fsync(self, ino):
        if self.files[ino].pages:
            os.fsync(self.scratch.fileno())
