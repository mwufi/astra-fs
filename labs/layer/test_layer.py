"""Run the native layer protocol and recovery checks with a disposable root."""

import contextlib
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


def call(p, op, fid=0, offset=0, length=0, data=b"", error=False, split=False):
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
    require(0 < code < 4096 if error else code == 0, (op, fid, offset, code))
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
    original = {1: rng.randbytes(18051), 2: rng.randbytes(16003)}
    expected = {fid: bytearray(data) for fid, data in original.items()}
    for fid, data in original.items():
        (base / str(fid)).write_bytes(data)
    writer = [binary, root]
    reader = [*writer, "--read-only"]

    def verify(p):
        for fid, data in expected.items():
            require(call(p, b"STAT", fid) == struct.pack("<Q", len(data)), "size changed")
            require(call(p, b"READ", fid, 0, len(data) + 5) == data, ("wrong bytes", fid))
            require(not call(p, b"READ", fid, len(data), 1), "read past EOF")

    def write(p, fid, offset, size, split=False):
        data = rng.randbytes(size)
        call(p, b"WRIT", fid, offset, data=data, split=split)
        expected[fid][offset:offset + size] = data
        lo = max(0, offset - 17)
        got = call(p, b"READ", fid, lo, size + 48)
        require(got == expected[fid][lo:lo + size + 48], (fid, offset, size))

    with daemon(*writer) as p:
        verify(p)
        refuse(*writer)
        call(p, b"STAT", 3, error=True)
        call(p, b"WRIT", 1, len(original[1]) - 1, data=b"xx", error=True)
        call(p, b"WRIT", 1, 2**64 - 1, data=b"xx", error=True)
        verify(p)
        write(p, 1, 4093, 4107, split=True)
        write(p, 2, 4093, 800)
        write(p, 1, 4089, 529)
        write(p, 2, len(original[2]) - 1, 1)
        for _ in range(80):
            fid, size = rng.choice((1, 2)), rng.randint(1, 5000)
            write(p, fid, rng.randint(0, len(original[fid]) - size), size)
        verify(p)
        call(p, b"SYNC")
        with daemon(*reader) as observer:
            verify(observer)
            call(observer, b"WRIT", 1, data=b"no", error=True)
            verify(observer)
            stop(observer)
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
    wal = root / "layer.wal"
    damaged = bytearray(wal.read_bytes())
    damaged[len(damaged) // 2] ^= 1
    wal.write_bytes(damaged)
    refuse(*writer)
    refuse(*reader)
    require(wal.read_bytes() == damaged, "corrupt history silently repaired")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="layer-") as temp:
        check(Path(sys.argv[1]).resolve(strict=True), Path(temp))
    print("Layer protocol, readback, SYNC, SIGKILL, STOP and corruption checks passed")
