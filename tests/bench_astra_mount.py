"""Time local writes through the live adapter or --mountpoint DISPOSABLE_WRITABLE_DIR.

Each JSON line includes one dirty read, all requested fsyncs and writer close.
Setup, full byte verification on reopen and cleanup are outside the timed loop.
Adapter mode uses the real SQLite journal with an empty branch and no publisher.
"""

import argparse
import contextlib
import json
import os
import random
import sys
import tempfile
from pathlib import Path
from time import perf_counter_ns
from unittest.mock import Mock, patch


class Adapter:
    """The subset of os calls used here, routed through the Linux callbacks."""

    def __init__(self, ops):
        self.ops = ops
        self.journal_writes = 0
        write = ops.fs.journal.write_batch

        def counted(edit, runs, **kwargs):
            runs = tuple(runs)
            self.journal_writes += len(runs)
            return write(edit, runs, **kwargs)

        ops.fs.journal.write_batch = counted

    def pwrite(self, fd, data, offset):
        return self.ops.write(None, data, offset, fd)

    def pread(self, fd, size, offset):
        return self.ops.read(None, size, offset, fd)

    def fsync(self, fd):
        self.ops.fsync(None, 0, fd)

    def open(self, path, flags):
        return self.ops.open(path, flags)

    def close(self, fd):
        try:
            if hasattr(self.ops, "flush"):
                self.ops.flush(None, fd)
        finally:
            self.ops.release(None, fd)


@contextlib.contextmanager
def target(directory):
    if directory is not None:
        fd, path = tempfile.mkstemp(prefix="astra-bench-", dir=directory)
        try:
            yield os, path, fd
        finally:
            os.unlink(path)
        return

    import astra_mount as live

    api = Mock()
    api.json.return_value = {"branch": "*", "subtree": None, "max_upload": 64 << 20}
    api.tree.return_value = {"commit": "0" * 64, "entries": []}
    with tempfile.TemporaryDirectory() as tmp, patch.object(live.astra.Gateway, "session"):
        with contextlib.closing(live.FileSystem(api, "main", Path(tmp).resolve())) as fs:
            ops = live.Operations(fs)
            yield Adapter(ops), "/sample", ops.create("/sample", 0o600)


def workload(count, size, pattern):
    rng = random.Random(42)
    writes = []
    expected = bytearray(count * size)
    end = 0
    for i in range(count):
        offset = i * size if pattern == "adjacent" else rng.randrange(count * size // 4 + 1)
        data = rng.randbytes(size)
        writes.append((offset, data))
        expected[offset:offset + size] = data
        end = max(end, offset + size)
    del expected[end:]
    return writes, expected


def measure(io, path, fd, writes, expected, every):
    syncs = sync_ns = 0
    start = perf_counter_ns()
    try:
        for i, (offset, data) in enumerate(writes, 1):
            if io.pwrite(fd, data, offset) != len(data):
                raise AssertionError(f"short write at {offset}")
            if i == max(1, len(writes) // 2):
                before = perf_counter_ns()
                if io.pread(fd, len(data), offset) != data:
                    raise AssertionError(f"dirty read mismatch at {offset}")
                read_ns = perf_counter_ns() - before
            if every and (i % every == 0 or i == len(writes)):
                before = perf_counter_ns()
                io.fsync(fd)
                sync_ns += perf_counter_ns() - before
                syncs += 1
    finally:
        closing = perf_counter_ns()
        io.close(fd)
    stop = perf_counter_ns()

    fd = io.open(path, os.O_RDONLY)
    try:
        for pos in range(0, len(expected) + 1, 1 << 20):
            if io.pread(fd, 1 << 20, pos) != expected[pos:pos + (1 << 20)]:
                raise AssertionError(f"reopened file mismatch in block starting at {pos}")
    finally:
        io.close(fd)
    return dict(total_ms=(stop - start) / 1e6, writes_per_s=len(writes) * 1e9 / (stop - start),
                fsyncs=syncs, fsync_ms=sync_ns / 1e6, close_ms=(stop - closing) / 1e6,
                dirty_read_ms=read_ns / 1e6, journal_writes=getattr(io, "journal_writes", None))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mountpoint", type=Path, help="use syscalls in this writable directory")
    parser.add_argument("--writes", type=int, default=512)
    parser.add_argument("--size", type=int, default=4096)
    parser.add_argument("--repeat", type=int, default=3)
    args = parser.parse_args()
    if not 1 <= args.writes <= 1_000_000 or args.repeat < 1:
        parser.error("use 1 to 1,000,000 writes and at least one trial")
    if not 1 <= args.size <= 1 << 20 or args.writes * args.size > 64 << 20:
        parser.error("use 1 byte to 1 MiB per write and at most 64 MiB per trial")
    if args.mountpoint is None:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
    for pattern, every in [("adjacent", 0), ("adjacent", 32), ("overlap", 32), ("adjacent", 1)]:
        writes, expected = workload(args.writes, args.size, pattern)
        for trial in range(1, args.repeat + 1):
            with target(args.mountpoint) as (io, path, fd):
                metrics = measure(io, path, fd, writes, expected, every)
            print(json.dumps(dict(mode="syscall" if args.mountpoint else "adapter",
                                  pattern=pattern, fsync_every=every, trial=trial,
                                  writes=args.writes, size=args.size, **metrics)), flush=True)


if __name__ == "__main__":
    main()
