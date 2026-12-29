"""Serialized client for the local Astra layer v1 pipe protocol."""

import errno
import itertools
import os
import select
import struct
import subprocess
import threading
import time

REQUEST = struct.Struct("<4sIQQ")
REPLY = struct.Struct("<IQ")
FILE_SIZE = struct.Struct("<Q")
MAX_IDENT = 1_000_000
# Even if the child writes every reply before we read, both directions fit
# within one atomic pipe write. An error frame is shorter than a success.
STAT_WINDOW = min(128, getattr(select, "PIPE_BUF", 512) // max(REQUEST.size, REPLY.size + FILE_SIZE.size))
MAX_IO = 4 << 20
TIMEOUT = 60


def _transfer(pipe, data, reading, deadline):
    view = memoryview(data)
    while view:
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError(errno.ETIMEDOUT, "layer pipe timed out")
        n = pipe.readinto(view) if reading else pipe.write(view)
        if n is None:
            poll = select.poll()
            poll.register(pipe, select.POLLIN if reading else select.POLLOUT)
            poll.poll(max(1, int(left * 1000)))
        elif n == 0:
            raise OSError(errno.EIO, "short layer frame")
        else:
            view = view[n:]


class Layer:
    """Own one native child. A failed exchange is never retried or resumed."""

    def __init__(self, binary, root, readonly=False):
        self._lock = threading.Lock()
        self._closed = False
        self._readonly = readonly
        command = [os.path.abspath(binary), os.path.abspath(root)]
        if readonly:
            command.append("--read-only")
        self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        bufsize=0, env={"PATH": os.defpath, "LANG": "C"})
        try:
            os.set_blocking(self.process.stdin.fileno(), False)
            os.set_blocking(self.process.stdout.fileno(), False)
        except BaseException:
            self._dispose()
            raise

    def _dispose(self):
        self._closed = True
        p = self.process
        if p.poll() is None:
            p.kill()
        p.wait()
        p.stdin.close()
        p.stdout.close()

    def _reply(self, op, size, deadline):
        header = bytearray(REPLY.size)
        _transfer(self.process.stdout, header, True, deadline)
        status, length = REPLY.unpack(header)
        if status:
            if length or status > 4095:
                raise OSError(errno.EIO, "invalid layer error frame")
            raise OSError(status, f"layer {op.decode()} failed")
        if op == b"READ":
            valid = length <= size
        else:
            valid = length == (FILE_SIZE.size if op == b"STAT" else 0)
        if not valid:
            raise OSError(errno.EIO, "invalid layer reply length")
        payload = bytearray(length)
        if length:
            _transfer(self.process.stdout, payload, True, deadline)
        return bytes(payload)

    def _call(self, op, ident=0, offset=0, size=0, data=b""):
        if op not in (b"SYNC", b"STOP") and not (isinstance(ident, int) and 1 <= ident <= MAX_IDENT):
            raise OSError(errno.EINVAL, "invalid layer inode")
        if not (isinstance(offset, int) and 0 <= offset < 1 << 64 and
                isinstance(size, int) and 0 <= size <= MAX_IO):
            raise OSError(errno.EINVAL, "invalid layer range")
        with self._lock:
            if self._closed:
                if op == b"STOP":
                    return
                raise OSError(errno.EBADF, "closed layer client")
            try:
                deadline = time.monotonic() + TIMEOUT
                _transfer(self.process.stdin, REQUEST.pack(op, ident, offset, size) + data,
                          False, deadline)
                payload = self._reply(op, size, deadline)
                if op == b"STOP":
                    self.process.stdin.close()
                    if self.process.wait(timeout=TIMEOUT) or self.process.stdout.read(1):
                        raise OSError(errno.EIO, "unclean layer shutdown")
                    self._dispose()
                return payload
            except subprocess.TimeoutExpired as exc:
                self._dispose()
                raise TimeoutError(errno.ETIMEDOUT, "layer did not stop") from exc
            except BaseException:
                self._dispose()
                raise

    def read(self, ident, offset, size):
        return self._call(b"READ", ident, offset, size)

    def write(self, ident, offset, data):
        if self._readonly:
            raise OSError(errno.EROFS, "read-only layer")
        if not isinstance(data, (bytes, bytearray, memoryview)) or memoryview(data).nbytes > MAX_IO:
            raise OSError(errno.EINVAL, "invalid layer write")
        body = bytes(data)
        self._call(b"WRIT", ident, offset, len(body), body)
        return len(body)

    def size(self, ident):
        return FILE_SIZE.unpack(self._call(b"STAT", ident))[0]

    def sizes(self, idents):
        """Pin sizes in request order using only STAT frames and one I/O deadline."""
        ids = tuple(itertools.islice(idents, MAX_IDENT + 1))
        if len(ids) > MAX_IDENT or any(not isinstance(i, int) or not 1 <= i <= MAX_IDENT for i in ids):
            raise OSError(errno.EINVAL, "invalid layer inode list")
        if len(ids) == 1:
            return [self.size(ids[0])]
        with self._lock:
            if self._closed:
                raise OSError(errno.EBADF, "closed layer client")
            result = []
            try:
                deadline = time.monotonic() + TIMEOUT
                for first in range(0, len(ids), STAT_WINDOW):
                    group = ids[first:first + STAT_WINDOW]
                    packet = b"".join(REQUEST.pack(b"STAT", ident, 0, 0) for ident in group)
                    _transfer(self.process.stdin, packet, False, deadline)
                    for _ in group:
                        result.append(FILE_SIZE.unpack(self._reply(b"STAT", 0, deadline))[0])
            except BaseException:
                # Some pipelined replies may remain unread. Never reuse the stream.
                self._dispose()
                raise
            return result

    def sync(self):
        self._call(b"SYNC")

    def close(self):
        self._call(b"STOP")

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            self.close()
        except OSError:
            if exc_type is None:
                raise
