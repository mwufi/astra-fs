"""python3 -IB bench_lookup.py /path/to/old /path/to/new > results.json

Each observation is a fresh process. Child CPU includes replay, STAT, reads
and STOP. Read wall time includes client IPC and byte-for-byte verification.
Add --saturated to instead compare pipelined single-byte writes and replay.
"""

import json
import random
import resource
import struct
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from time import perf_counter_ns as clock

BLOCK, SIZE = 4096, 64 << 20
SPREAD, TINY, READS = 12288, 12288, 4096
HOT = SIZE - 2 * BLOCK


def call(proc, op, offset=0, length=0, data=b""):
    fid = 0 if op in (b"STOP", b"SYNC") else 1
    proc.stdin.write(struct.pack("<4sIQQ", op, fid, offset, length) + data)
    proc.stdin.flush()
    status, n = struct.unpack("<IQ", proc.stdout.read(12))
    expected = {b"READ": length, b"STAT": 8}.get(op, 0)
    if status or n != expected or len(reply := proc.stdout.read(n)) != n:
        raise RuntimeError((op, offset, length, status, n))
    return reply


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


def fixture(old, root):
    rng = random.Random(78198)
    image = bytearray(SIZE)
    for i in range(0, SIZE, 1 << 20):
        image[i:i + (1 << 20)] = rng.randbytes(1 << 20)
    (root / "base").mkdir(mode=0o700)
    (root / "base/1").write_bytes(image)
    pages = list(range(0, HOT, BLOCK))
    rng.shuffle(pages)
    hits, misses = pages[:SPREAD], pages[SPREAD:]
    with server(old, root) as writer:
        def edit(at, n):
            data = rng.randbytes(n)
            call(writer, b"WRIT", at, n, data)
            image[at:at+n] = data

        for at in hits:
            edit(at, BLOCK)
        edit(HOT, BLOCK)
        call(writer, b"SYNC")
        for _ in range(TINY):
            edit(HOT + 32 * rng.randrange(BLOCK // 32), 32)
        call(writer, b"SYNC")

    # The last page is untouched. A read crossing into it also needs base bytes.
    hot = [(HOT, BLOCK), (HOT + 13, 1000), (HOT + BLOCK // 2, BLOCK)]
    return image, {
        "replay_only": [],
        "half_miss": [(rng.choice(hits if i % 2 else misses), BLOCK) for i in range(READS)],
        "prior_hit": [(rng.choice(hits), BLOCK) for _ in range(READS)],
        "hot_overlap": [(HOT + 32 * rng.randrange(BLOCK // 32), 32) if i % 4 == 3
                        else hot[i % 4] for i in range(READS)],
    }


def observe(binary, root, image, queries):
    before = resource.getrusage(resource.RUSAGE_CHILDREN)
    start = clock()
    with server(binary, root, "--read-only") as reader:
        if call(reader, b"STAT") != struct.pack("<Q", SIZE):
            raise ValueError("wrong base size")
        ready = clock()
        for at, length in queries:
            if call(reader, b"READ", at, length) != image[at:at+length]:
                raise ValueError(f"wrong read at {at} length {length}")
        done = clock()
    stop = clock()
    after = resource.getrusage(resource.RUSAGE_CHILDREN)
    user = (after.ru_utime - before.ru_utime) * 1000
    system = (after.ru_stime - before.ru_stime) * 1000
    return dict(observer_cpu_ms=user + system, user_ms=user, system_ms=system,
                startup_ms=(ready - start) / 1e6, reads_wall_ms=(done - ready) / 1e6,
                observer_wall_ms=(stop - start) / 1e6)


def main(old, new):
    with tempfile.TemporaryDirectory(prefix="layer-lookup-") as tmp:
        root = Path(tmp)
        image, cases = fixture(old, root)
        runs = []
        order = [("old", old), ("new", new)]
        for pair in range(2):
            for case, queries in cases.items():
                for label, binary in order:
                    runs.append(dict(pair=pair, case=case, binary=label, reads=len(queries),
                                     **observe(binary, root, image, queries)))
            order.reverse()
        print(json.dumps(dict(base_bytes=SIZE, wal_bytes=(root / "layer.wal").stat().st_size,
                              spread_4k=SPREAD, hot_4k=1, hot_32b=TINY, runs=runs), indent=2))


def saturated(binaries):
    rng = random.Random(65536)
    request = struct.Struct("<4sIQQ").pack
    reply = struct.Struct("<IQ").pack
    stream = bytearray()
    page = bytearray(BLOCK)
    for i in range(65536):
        at = i if i < BLOCK else rng.randrange(BLOCK)
        page[at] = rng.randrange(256)
        stream.extend(request(b"WRIT", 1, at, 1) + page[at:at+1])
    # Overflow must be rejected without changing the page or poisoning STOP.
    page_read = request(b"READ", 1, 0, BLOCK) + request(b"STOP", 0, 0, 0)
    stream.extend(request(b"WRIT", 1, 0, 1) + bytes([page[0] ^ 255]) + page_read)
    result = reply(0, BLOCK) + page + reply(0, 0)
    written = reply(0, 0) * 65536 + reply(28, 0) + result

    def run(cmd, requests, expected):
        before = resource.getrusage(resource.RUSAGE_CHILDREN)
        out = subprocess.run(cmd, input=requests, stdout=subprocess.PIPE,
                             timeout=60, check=True, env={}).stdout
        after = resource.getrusage(resource.RUSAGE_CHILDREN)
        if out != expected:
            raise ValueError("incorrect saturation or replay result")
        return 1000 * (after.ru_utime - before.ru_utime + after.ru_stime - before.ru_stime)

    runs = []
    order = list(enumerate(binaries))
    for pair in range(2):
        for i, binary in order:
            with tempfile.TemporaryDirectory(prefix="layer-byte-") as tmp:
                root = Path(tmp)
                (root / "base").mkdir(mode=0o700)
                (root / "base/1").write_bytes(bytes(BLOCK))
                write = run([binary, root], stream, written)
                replay = run([binary, root, "--read-only"], page_read, result)
                runs.append(dict(pair=pair, binary=i, writer_cpu_ms=write, replay_cpu_ms=replay))
        order.reverse()
    print(json.dumps(runs, indent=2))


if __name__ == "__main__":
    if sys.argv[-1] == "--saturated":
        saturated(sys.argv[1:-1])
    else:
        main(*sys.argv[1:])
