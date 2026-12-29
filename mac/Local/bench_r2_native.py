"""Exercise pinned native readers over the private R2 socket without a network."""

import argparse
import contextlib
import hashlib
import io
import json
import random
import re
import statistics
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parents[1])]
import r2_native

from bridges.mount import Engine, _Stream
from reference.driftfs.chunk import MAX_SIZE
from reference.driftfs.layout import Packer
from reference.driftfs.repo import Repo
from reference.driftfs.store import S3Store

MIB = 1 << 20
BUCKET = "benchmark"
PREFIX = "fixture"


class MemorySDK:
    """Only serve exact fixture objects. Count pack traffic including read amplification."""

    def __init__(self, root):
        self.objects = {
            f"{PREFIX}/{p.relative_to(root).as_posix()}": p.read_bytes()
            for p in root.rglob("*")
            if p.is_file()
        }
        self.lock = threading.Lock()
        self.gets = self.size = 0

    def get_object(self, *, Bucket, Key, Range=None):
        if Bucket != BUCKET:
            raise ValueError("wrong bucket")
        data = self.objects[Key]
        result = {"ETag": '"synthetic"'}
        if Range is not None:
            span = re.fullmatch(r"bytes=(\d+)-(\d+)", Range)
            if not span or not 0 <= int(span[1]) <= int(span[2]) < len(data):
                raise ValueError("invalid range")
            result["ContentRange"] = f"bytes {span[1]}-{span[2]}/{len(data)}"
            data = data[int(span[1]) : int(span[2]) + 1]
        if Key.startswith(f"{PREFIX}/packs/"):
            with self.lock:
                self.gets += 1
                self.size += len(data)
        return dict(result, Body=io.BytesIO(data), ContentLength=len(data))


def fixture(root):
    empty = root / "empty"
    empty.mkdir()
    repo = Repo(root / "store", workers=1)
    start = repo.push("main", empty)
    data = hashlib.shake_256(b"relay").digest(2 * MAX_SIZE)
    packer = Packer({}, repo.io.put)
    chunks = [packer.add(data[:MAX_SIZE]), packer.add(data[MAX_SIZE:])]
    packer.flush()
    asset = {"kind": "file", "mode": 0o644, "mtime": 0, "size": len(data), "chunks": chunks}
    pin = repo.publish("main", start.id, dict(start.entries, asset=asset), {}).id
    return MemorySDK(root / "store"), pin, data


def workloads(size, scale, readers):
    def random_reads(index, count):
        rng = random.Random(index)
        return [(rng.randrange(size - 4096 + 1), 4096) for _ in range(count * scale)]

    yield "random", [random_reads(0, 1024)]
    yield "sequential", [[(i, MIB) for i in range(0, size, MIB)] * (4 * scale)]
    yield "concurrent", [random_reads(i, 256) for i in range(readers)]


def measure(binary, sdk, pin, data, queues):
    engine = Engine(binary, f"s3://{BUCKET}/{PREFIX}")
    ready = threading.Barrier(len(queues), timeout=30)
    sdk.gets = sdk.size = 0

    def run(queue):
        try:
            start = time.perf_counter_ns()
            with contextlib.closing(_Stream(engine, pin, False, False, 30)) as reader:
                startup = time.perf_counter_ns() - start
                samples = []
                ready.wait()
                begin = time.perf_counter_ns()
                for offset, size in queue:
                    before = time.perf_counter_ns()
                    result = reader.read("asset", offset, size)
                    samples.append(time.perf_counter_ns() - before)
                    if len(result) != size or not data.startswith(result, offset):
                        raise AssertionError((offset, size))
                return startup, begin, time.perf_counter_ns(), samples
        except BaseException:
            ready.abort()
            raise

    with ThreadPoolExecutor(max_workers=len(queues)) as pool:
        times = list(pool.map(run, queues))
    startup, begin, end, samples = zip(*times)
    elapsed = (max(end) - min(begin)) / 1e9
    latencies = sorted(ns for group in samples for ns in group)
    if not sdk.gets:
        raise AssertionError("no remote data reads")
    return {
        "open_ms": statistics.median(startup) / 1e6,
        "p50_us": statistics.median(latencies) / 1e3,
        "p95_us": latencies[(len(latencies) * 95 - 1) // 100] / 1e3,
        "ops_s": len(latencies) / elapsed,
        "mib_s": sum(n for queue in queues for _, n in queue) / MIB / elapsed,
        "pack_gets": sdk.gets,
        "pack_bytes": sdk.size,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", nargs="+", type=Path)
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--scale", type=int, default=1)
    parser.add_argument("--readers", type=int, default=4)
    args = parser.parse_args()
    if min(args.rounds, args.scale, args.readers) < 1:
        parser.error("expected positive rounds, scale and reader count")
    with tempfile.TemporaryDirectory() as tmp:
        sdk, pin, data = fixture(Path(tmp))
    with r2_native.transport(S3Store(BUCKET, PREFIX, client=sdk)):
        for name, queues in workloads(len(data), args.scale, args.readers):
            runs = {b: [] for b in args.binary}
            for i in range(args.rounds):
                for b in args.binary[:: 1 if i % 2 == 0 else -1]:
                    runs[b].append(measure(b, sdk, pin, data, queues))
            traffic = {
                (s["pack_gets"], s["pack_bytes"]) for series in runs.values() for s in series
            }
            if len(traffic) != 1:
                raise AssertionError(f"inconsistent pack traffic for {name}: {traffic}")
            for binary, series in runs.items():
                medians = {k: round(statistics.median(s[k] for s in series), 2) for k in series[0]}
                report = {
                    "binary": binary.name,
                    "workload": name,
                    "readers": len(queues),
                    "requests": sum(map(len, queues)),
                    **medians,
                }
                print(json.dumps(report), flush=True)


if __name__ == "__main__":
    main()
