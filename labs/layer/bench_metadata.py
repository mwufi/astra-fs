"""python3 -IB bench_metadata.py /absolute/path/to/astra-layer

CPU covers the whole writer including seeding and STOP. SYNC wall samples
exclude the seed barrier and start after each subsequent WRIT reply.
"""

import json
import math
import random
import resource
import struct
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from statistics import median
from time import perf_counter_ns as clock

BLOCK, FILES, EDITS = 4096, 1000, 64


def call(proc, op, fid=0, at=0, data=b""):
    proc.stdin.write(struct.pack("<4sIQQ", op, fid, at, len(data)))
    if op == b"WRIT":
        proc.stdin.write(data)
    proc.stdin.flush()
    status, n = struct.unpack("<IQ", proc.stdout.read(12))
    expected = data if op == b"READ" else b""
    if status or n != len(expected) or proc.stdout.read(n) != expected:
        raise ValueError((op, fid, at, status, n))


@contextmanager
def server(*cmd):
    with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, env={}) as proc:
        try:
            yield proc
            call(proc, b"STOP")
            if proc.wait(timeout=10):
                raise subprocess.CalledProcessError(proc.returncode, cmd)
        finally:
            if proc.poll() is None:
                proc.kill()


def trial(binary, root, live, payloads):
    # Identical sparse base, 1000 distinct live pages and 1000 seed records.
    # Assign each page either to a different inode or to the same large file.
    base = root / "base"
    base.mkdir(mode=0o700)
    expected = {}
    for fid in range(1, FILES + 1):
        expected[fid] = bytearray(BLOCK * (FILES if fid == 1 else 1))
        with (base / str(fid)).open("xb") as out:
            out.truncate(len(expected[fid]))
    samples = []
    before = resource.getrusage(resource.RUSAGE_CHILDREN)
    with server(binary, root) as writer:
        for i, data in enumerate(payloads[:FILES]):
            fid, at = (1, i * BLOCK) if live == 1 else (i + 1, 0)
            call(writer, b"WRIT", fid, at, data)
            expected[fid][at:at+BLOCK] = data
        call(writer, b"SYNC")
        for data in payloads[FILES:]:
            call(writer, b"WRIT", 1, 0, data)
            start = clock()
            call(writer, b"SYNC")
            samples.append(clock() - start)
    after = resource.getrusage(resource.RUSAGE_CHILDREN)
    user = 1000 * (after.ru_utime - before.ru_utime)
    system = 1000 * (after.ru_stime - before.ru_stime)
    expected[1][:BLOCK] = payloads[-1]
    with server(binary, root, "--read-only") as reader:
        for fid, data in expected.items():
            call(reader, b"READ", fid, 0, data)
    return dict(live=live, writer_cpu_ms=user + system, user_ms=user, system_ms=system,
                sync_ns=samples, wal_bytes=(root / "layer.wal").stat().st_size)


def summary(rows):
    ns = sorted(t for row in rows for t in row["sync_ns"])
    quantiles = {f"p{p}": ns[math.ceil(len(ns) * p / 100) - 1] / 1e6 for p in (50, 95, 99)}
    return dict(sync_samples=len(ns), sync_ms=quantiles,
                median_writer_cpu_ms=median(r["writer_cpu_ms"] for r in rows))


def main(binary):
    orders = [(1, FILES), (FILES, 1)] * 3
    random.Random(78198).shuffle(orders)
    runs = []
    for pair, order in enumerate(orders):
        rng = random.Random(1234 + pair)
        payloads = [rng.randbytes(BLOCK) for _ in range(FILES + EDITS)]
        for live in order:
            with tempfile.TemporaryDirectory(prefix="layer-meta-") as tmp:
                runs.append(dict(pair=pair, **trial(binary, Path(tmp), live, payloads)))
    if len({row["wal_bytes"] for row in runs}) != 1:
        raise ValueError("unequal WAL sizes")
    totals = {n: summary([row for row in runs if row["live"] == n]) for n in (1, FILES)}
    print(json.dumps(dict(seed_pages=FILES, edits=EDITS, block_bytes=BLOCK,
                          summary=totals, runs=runs)))


if __name__ == "__main__":
    main(*sys.argv[1:])
