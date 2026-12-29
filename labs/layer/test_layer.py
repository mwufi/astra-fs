"""Run the native layer protocol and recovery checks with a disposable root."""

import contextlib
import errno
import os
import random
import select
import signal
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REQUEST = struct.Struct("<4sIQQ")
REPLY = struct.Struct("<IQ")
MAX_IO = 4 << 20
LAST_ID = 1_000_000


def require(ok, detail):
    if not ok:
        raise AssertionError(detail)


@contextlib.contextmanager
def daemon(*cmd):
    with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, env={}) as p:
        try:
            yield p
        finally:
            if p.poll() is None:
                p.kill()
            p.wait(timeout=5)


def exact(p, size):
    data = bytearray()
    while len(data) < size:
        require(select.select([p.stdout], [], [], 5)[0], "reply timeout")
        part = os.read(p.stdout.fileno(), size - len(data))
        require(part, "unexpected EOF")
        data.extend(part)
    return data


def call(p, op, fid=0, offset=0, length=0, data=b"", error=0, split=False):
    frame = REQUEST.pack(op, fid, offset, len(data) if data else length) + data
    if split:
        for n in (1, 8, 14, 4, 137):
            p.stdin.write(frame[:n])
            p.stdin.flush()
            frame = frame[n:]
            time.sleep(.002)
    p.stdin.write(frame)
    p.stdin.flush()
    code, n = REPLY.unpack(exact(p, REPLY.size))
    require(code == error, (op, fid, offset, code, error))
    limit = 0 if error else {b"READ": length, b"STAT": 8}.get(op, 0)
    require(n <= limit, (op, code, n))
    return exact(p, n)


def stop(p):
    call(p, b"STOP")
    require(p.wait(timeout=5) == 0 and not p.stdout.read(), "unclean stop")


def refuse(*cmd):
    probe = REQUEST.pack(b"STAT", 1, 0, 0) + REQUEST.pack(b"STOP", 0, 0, 0)
    result = subprocess.run(cmd, input=probe, capture_output=True, timeout=5, env={})
    require(result.returncode > 0 and not result.stdout, result)


def check(binary, root):
    rng = random.Random(2026)
    base = root / "base"
    base.mkdir(mode=0o700)
    original = {1: rng.randbytes(18051), 2: rng.randbytes(16003), LAST_ID: rng.randbytes(MAX_IO + 173)}
    expected = {fid: bytearray(data) for fid, data in original.items()}
    for fid, data in original.items():
        (base / str(fid)).write_bytes(data)
    writer = [binary, root]
    reader = [*writer, "--read-only"]

    def verify(p, files=expected):
        for fid, data in files.items():
            require(call(p, b"STAT", fid) == struct.pack("<Q", len(data)), "size changed")
            for start in range(0, len(data), MAX_IO):
                n = min(MAX_IO, len(data) - start + 5)
                got = call(p, b"READ", fid, start, n)
                require(got == data[start:start + n], ("wrong bytes", fid, start))
            require(not call(p, b"READ", fid, len(data), 1), "read past EOF")

    def write(p, fid, offset, size, split=False):
        data = rng.randbytes(size)
        call(p, b"WRIT", fid, offset, data=data, split=split)
        expected[fid][offset:offset + size] = data
        lo = offset if size == MAX_IO else max(0, offset - 17)
        n = min(MAX_IO, size + 48)
        require(call(p, b"READ", fid, lo, n) == expected[fid][lo:lo + n], (fid, offset, size))

    wal = root / "layer.wal"
    with daemon(*reader) as observer:
        verify(observer)
        stop(observer)
    require(not wal.exists(), "reader initialized a log")
    with daemon(*writer) as p:
        verify(p)
        refuse(*writer)
        for op in (b"SYNC", b"STOP"):
            call(p, op, 1, error=errno.EINVAL)
        call(p, b"STAT", 1, 1, error=errno.EINVAL)
        call(p, b"STAT", 3, error=errno.ENOENT)
        for fid in (0, LAST_ID + 1, 2**32 - 1):
            call(p, b"STAT", fid, error=errno.EINVAL)
            call(p, b"WRIT", fid, data=b"xx", error=errno.EINVAL)
        for pos in (len(original[1]) - 1, 2**64 - 1):
            call(p, b"WRIT", 1, pos, data=b"xx", error=errno.EINVAL)
        call(p, b"READ", LAST_ID, length=MAX_IO + 1, error=errno.EINVAL)
        # Fits this file, exceeds the protocol cap. Drain the entire rejected frame.
        call(p, b"WRIT", LAST_ID, data=bytes(MAX_IO + 1), error=errno.EINVAL)
        verify(p)
        write(p, LAST_ID, 1, MAX_IO)
        write(p, LAST_ID, MAX_IO - 55, 181)
        write(p, 1, 4093, 4107, split=True)
        write(p, 2, 4093, 800)
        write(p, 1, 4089, 529)
        write(p, 2, len(original[2]) - 1, 1)
        for i in range(720):
            fid = rng.choice((1, 2, LAST_ID))
            offset = rng.randint(1, 3) * 4096 + rng.randint(-511, 511)
            if i % 31 == 0:
                write(p, fid, 4096, 4096)
            else:
                write(p, fid, offset, rng.randint(1, 1024), split=i % 23 == 0)
        verify(p)
        with daemon(*reader) as observer:
            verify(observer, original)
            stop(observer)
        call(p, b"SYNC")
        with daemon(*reader) as observer:
            verify(observer)
            call(observer, b"WRIT", 1, data=b"no", error=errno.EROFS)
            verify(observer)
            stop(observer)
        # Leave the oracle at the SYNC boundary when killing the dirty writer.
        for fid, saved in expected.items():
            dirty = bytes(x ^ 255 for x in saved[4093:4107])
            call(p, b"WRIT", fid, 4093, data=dirty)
            require(call(p, b"READ", fid, 4093, len(dirty)) == dirty, "missing dirty edit")
        p.kill()
        require(p.wait(timeout=5) == -signal.SIGKILL, "writer was not killed")

    with daemon(*writer) as p:
        verify(p)
        write(p, 1, 3, 333)
        stop(p)  # No SYNC. STOP must drain the final dirty write.
    with daemon(*reader) as observer:
        verify(observer)
        stop(observer)
    for fid, data in original.items():
        require((base / str(fid)).read_bytes() == data, "base changed")
    with daemon(*writer) as p:
        call(p, b"WRIT", 1, 0, data=b"lost")
        moved = root / "moved"
        wal.rename(moved)
        wal.write_bytes(moved.read_bytes())
        call(p, b"SYNC", error=errno.EIO)
        require(p.wait(timeout=5) == 1 and not p.stdout.read(), "stale log accepted")
        require(wal.read_bytes() == moved.read_bytes(), "wrote to the wrong log")
    moved.replace(wal)
    damaged = bytearray(wal.read_bytes())
    damaged[len(damaged) // 2] ^= 1
    wal.write_bytes(damaged)
    refuse(*writer)
    refuse(*reader)
    require(wal.read_bytes() == damaged, "corrupt history silently repaired")
    with wal.open("wb") as f:
        f.truncate((128 << 20) + 1)
    refuse(*reader)
    refuse(*writer)


def identity(binary, root):
    writer = (binary, root)
    reader = (*writer, "--read-only")
    base, wal, marker = root / "base", root / "layer.wal", root / "layer.init"
    base.mkdir()
    for fid in ("1", "2"):
        (base / fid).write_bytes(b"abcdef")
    other = root / "other"
    other.mkdir()
    (other / "1").write_bytes(b"UVWXYZ")
    saved = root / "saved"

    with daemon(*reader) as p:
        require(call(p, b"READ", 1, 0, 6) == b"abcdef", "initial read")
        base.rename(saved)
        base.symlink_to(other)
        call(p, b"READ", 1, 0, 6, error=errno.EIO)
        refuse(*reader)
        base.unlink()
        saved.rename(base)
        (base / "1").rename(saved)
        (base / "1").symlink_to(other / "1")
        call(p, b"READ", 1, 0, 6, error=errno.EIO)
        with daemon(*reader) as cold:
            call(cold, b"STAT", 1, error=errno.EIO)
            call(cold, b"READ", 1, 0, 6, error=errno.EIO)
            stop(cold)
        (base / "1").unlink()
        (base / "1").write_bytes(b"UVWXYZ")
        call(p, b"READ", 1, 0, 6, error=errno.EIO)
        saved.replace(base / "1")
        stop(p)
    require(not marker.exists() and not wal.exists(), "observer mutated fresh root")

    with daemon(*writer) as p:
        call(p, b"WRIT", 2, 1, data=b"X")
        call(p, b"SYNC")
        stable = wal.read_bytes()
        call(p, b"WRIT", 1, 0, data=b"bad")
        (base / "1").rename(saved)
        (base / "1").write_bytes(b"UVWXYZ")
        call(p, b"SYNC", error=errno.EIO)
        require(p.wait(timeout=5) == 1 and wal.read_bytes() == stable, "poisoned peer")
    with daemon(*reader) as p:
        require(call(p, b"READ", 2, 0, 6) == b"aXcdef", "lost synced peer")
        stop(p)

    init = marker.read_bytes()
    wal.rename(saved)
    refuse(*writer)
    refuse(*reader)
    require(not wal.exists() and marker.read_bytes() == init, "silently reinitialized")
    wal.write_bytes(stable)
    refuse(*writer)
    refuse(*reader)
    saved.replace(wal)
    marker.write_bytes(init[:-1])
    refuse(*writer)
    refuse(*reader)
    marker.unlink()
    saved.write_bytes(init)
    marker.symlink_to(saved)
    refuse(*reader)
    refuse(*writer)
    marker.unlink()
    # An earlier ALOG/02 writer has no marker. Adopt only after checked replay.
    with daemon(*reader) as p:
        require(call(p, b"READ", 2, 0, 6) == b"aXcdef", "legacy read")
        stop(p)
    require(not marker.exists(), "observer rewrote existing root")
    with daemon(*writer) as p:
        stop(p)
    require(marker.read_bytes() == init and wal.read_bytes() == stable, "migration changed log")
    with daemon(*writer) as p:
        call(p, b"WRIT", 2, 2, data=b"Z")
        marker.unlink()
        call(p, b"SYNC", error=errno.EIO)
        require(p.wait(timeout=5) == 1 and wal.read_bytes() == stable, "lost marker ignored")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="layer-") as temp:
        check(Path(sys.argv[1]).resolve(strict=True), Path(temp))
    with tempfile.TemporaryDirectory(prefix="layer-id-") as temp:
        identity(Path(sys.argv[1]).resolve(strict=True), Path(temp))
    print("Layer protocol, SYNC, SIGKILL, STOP, identity and corruption checks passed")
