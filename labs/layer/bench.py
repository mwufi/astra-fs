"""Run with python3 bench.py /path/to/astra-layer. Emit four verified trials as JSON."""

import json
import math
import os
import random
import struct
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from time import perf_counter_ns as clock

EDITS = 128
STRIDE = (64 << 20) // EDITS


def request(proc, op, offset=0, length=0, data=b""):
    file_id = 1 if op in (b"READ", b"WRIT") else 0
    proc.stdin.write(struct.pack("<4sIQQ", op, file_id, offset, length))
    if data:
        proc.stdin.write(data)
    proc.stdin.flush()
    status, count = struct.unpack("<IQ", proc.stdout.read(12))
    if status:
        raise OSError(status, f"{op!r} at {offset}")
    if op == b"READ":
        if count != length or len(block := proc.stdout.read(count)) != length:
            raise ValueError(f"short read at {offset}")
        return block


@contextmanager
def server(binary, root, *flags):
    with subprocess.Popen([binary, root, *flags], stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
        try:
            yield proc
            request(proc, b"STOP")
            if proc.wait(timeout=10):
                raise subprocess.CalledProcessError(proc.returncode, proc.args)
        finally:
            if proc.poll() is None:
                proc.kill()


def provision(root):
    base = root / "base"
    base.mkdir(mode=0o700)
    rng = random.Random(1234)
    with (base / "1").open("xb") as image:
        for _ in range(EDITS):
            image.write(rng.randbytes(STRIDE))
        image.flush()
        os.fsync(image.fileno())
    for path in (base, root):
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def stats(samples):
    ordered = sorted(samples)
    return {key: ordered[math.ceil(p * len(ordered) / 100) - 1] / 1e6
            for key, p in (("p50", 50), ("p95", 95), ("p99", 99), ("max", 100))}


def trial(binary, root, size, group):
    provision(root)
    rng = random.Random(5678)
    edits = [rng.randbytes(size) for _ in range(EDITS)]
    wal = root / "layer.wal"
    latencies, syncs = [], []
    with server(binary, root) as writer:
        request(writer, b"READ", 0, 4096)  # Wait for initial open outside the measured interval.
        initial = wal.stat().st_size
        start = clock()
        for first in range(0, EDITS, group):
            issued = []
            for i in range(first, first + group):
                issued.append(clock())
                request(writer, b"WRIT", i * STRIDE, size, edits[i])
            before = clock()
            request(writer, b"SYNC")
            done = clock()
            syncs.append(done - before)
            latencies.extend(done - t for t in issued)
        growth = wal.stat().st_size - initial
        opened = clock()
        with server(binary, root, "--read-only") as reader:
            block = request(reader, b"READ", (EDITS - 1) * STRIDE, 4096)
            startup = clock() - opened
            if block != edits[-1][:4096]:
                raise ValueError("observer missed final edit")
            rng = random.Random(1234)
            for i, data in enumerate(edits):
                expected = data + rng.randbytes(STRIDE)[size:]
                if request(reader, b"READ", i * STRIDE, STRIDE) != expected:
                    raise ValueError(f"image mismatch at stride {i}")
    groups = latencies[::group]
    return dict(edit_bytes=size, edits=EDITS, edits_per_sync=group, wal_initial_bytes=initial,
                wal_growth_bytes=growth, wall_ms=(done - start) / 1e6, observer_ms=startup / 1e6,
                write_to_sync_ms=stats(latencies), group_ms=stats(groups), sync_ms=stats(syncs),
                raw_ns=dict(write_to_sync=latencies, group=groups, sync=syncs,
                            wall=done - start, observer=startup))


if __name__ == "__main__":
    results = []
    for size in (4096, 16384):
        for group in (1, EDITS):
            with tempfile.TemporaryDirectory(prefix="layer-") as temp:
                results.append(trial(sys.argv[1], Path(temp), size, group))
    print(json.dumps(results))
