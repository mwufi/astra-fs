"""Time local durable layer v1 writes, crash immediately, then verify a fresh observer.

Run python3 -IB tests/bench_layer.py /path/to/astra-layer --rounds 6.
Each JSON line is one disposable 64 MiB image. Times are milliseconds.
"""

import argparse
import contextlib
import json
import math
import resource
import signal
import sys
import tempfile
from pathlib import Path
from time import perf_counter_ns as now

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from layer_client import Layer, MAX_IO
from lsvd_lab import workload


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def times(samples):
    ordered = sorted(samples)
    result = {"total": round(sum(samples) / 1e6, 4)}
    if len(samples) > 1:
        for p in (50, 95, 99):
            result[f"p{p}"] = round(ordered[math.ceil(p * len(samples) / 100) - 1] / 1e6, 4)
    return result


def cpu():
    r = resource.getrusage(resource.RUSAGE_CHILDREN)
    return r.ru_utime + r.ru_stime


def checked_reads(reader, expected, offsets, size):
    durations = []
    for offset in offsets:
        begin = now()
        result = reader.read(1, offset, size)
        durations.append(now() - begin)
        require(result == expected[offset:offset + size], "random read mismatch")
    return times(durations)


def trial(binary, root, seed, case, image, edits, each):
    base = root / "base"
    base.mkdir()
    (base / "1").write_bytes(image)
    expected = bytearray(image)
    for offset, data in edits:
        expected[offset:offset + len(data)] = data

    # No READs before overwriting. Include all SYNCs in the durable interval.
    writes, barriers, durable = [], [], []
    before_cpu = cpu()
    start = now()
    with Layer(binary, root) as client:
        require(client.size(1) == len(image), "unexpected initial size")
        ready = now()
        batch = ready
        for i, (offset, block) in enumerate(edits):
            begin = now()
            n = client.write(1, offset, block)
            ack = now()
            require(n == len(block), "short write")
            writes.append(ack - begin)
            if each or i == len(edits) - 1:
                sync_start = now()
                client.sync()
                done = now()
                barriers.append(done - sync_start)
                durable.append(done - batch)
                batch = done

        # STOP would flush dirty state and weaken the recovery check.
        client.process.kill()
        require(client.process.wait(timeout=10) == -signal.SIGKILL, "writer did not die by SIGKILL")
        with contextlib.suppress(OSError):
            client.close()
    writer_cpu = cpu() - before_cpu
    log_bytes = sum(p.stat().st_size for p in root.rglob("*") if p.is_file() and base not in p.parents)

    # Include replay in the observer's startup time. Verify both base gaps
    # and all overwritten bytes independently of the scattered read sample.
    _, size, offsets = next(workload.reads(seed))
    restart = now()
    with Layer(binary, root, readonly=True) as reader:
        require(reader.size(1) == len(expected), "recovery length mismatch")
        replayed = now()
        reads = checked_reads(reader, expected, offsets, size)
        changed = checked_reads(reader, expected, (at for at, _ in edits), size)
        for at in range(0, len(expected), MAX_IO):
            require(reader.read(1, at, MAX_IO) == expected[at:at + MAX_IO], "recovery mismatch")
    require((base / "1").read_bytes() == image, "modified base")
    return dict(case=case, seed=seed, writes=len(edits), syncs=len(barriers), log_bytes=log_bytes,
                writer_open_ms=round((ready - start) / 1e6, 4), writer_cpu_ms=round(writer_cpu * 1000, 4),
                open_to_durable_ms=round((done - start) / 1e6, 4),
                ack_ms=times(writes), sync_ms=times(barriers), durable_ms=times(durable),
                observer_open_ms=round((replayed - restart) / 1e6, 4),
                random_read_ms=reads, changed_read_ms=changed,
                verified_bytes=len(expected))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--rounds", type=int, default=6)
    args = parser.parse_args()
    if args.rounds < 1:
        parser.error("rounds must be positive")
    binary = args.binary.resolve(strict=True)
    image = workload.initial()
    orders = workload.order(("spread_sync", "spread_batch", "hot_batch"), args.rounds)
    for n, order in enumerate(orders):
        seed = workload.SEED + n
        traces = {name: edits for name, size, edits in workload.writes(seed) if size == 4096}
        spread = traces["spread_4096"]
        cases = {"spread_sync": (spread[:32], True), "spread_batch": (spread, False),
                 "hot_batch": (traces["hot_4096"], False)}
        for case in order:
            with tempfile.TemporaryDirectory(prefix="layer-bench-") as tmp:
                report = trial(binary, Path(tmp).resolve(), seed, case, image, *cases[case])
            print(json.dumps(report), flush=True)


if __name__ == "__main__":
    main()
