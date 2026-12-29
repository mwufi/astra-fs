"""Time a fixed local 1,026-file scan on fresh DRIFT/1 pipes and native checkout."""

import argparse
import json
import os
from pathlib import Path
import resource
import shutil
import statistics
import struct
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from bridges.mount import Engine, Snapshot, _Stream
from scripts.labs_monorepo import fixture

MODES = ("snapshot", "snapshot-packs", "pipe-packs", "batch", "checkout")


class BatchEngine(Engine):
    def command(self, stats=False):
        # _Stream appends the serve command after the global arguments.
        return [*super().command(stats), "--batch-small"]


def batch(stream, names):
    ids = [stream.rows[name] for name in names]
    sizes = [stream.entries[name]["size"] for name in names]
    request = struct.pack(f"<QQQ{len(ids)}Q", (1 << 64) - 1, len(ids), sum(sizes), *ids)
    pending = memoryview(request)
    while pending:
        used = stream.process.stdin.write(pending)
        if not used:
            raise OSError("short batch request")
        pending = pending[used:]
    deadline = time.monotonic() + 30
    length, = struct.unpack("<Q", stream._receive(8, deadline))
    if length != sum(sizes):
        raise ValueError("incorrect batch length")
    body = stream._receive(length, deadline)
    result = {}
    pos = 0
    for name, size in zip(names, sizes):
        result[name] = bytes(body[pos:pos + size])
        pos += size
    return result


def cpu(which):
    usage = resource.getrusage(which)
    return usage.ru_stime + usage.ru_utime


def trial(mode, binary, store, pin, names, files):
    engine = (BatchEngine if mode == "batch" else Engine)(binary, store)
    with tempfile.TemporaryFile() as log:
        engine.reader_stderr = log
        child, client = cpu(resource.RUSAGE_CHILDREN), cpu(resource.RUSAGE_SELF)
        start = time.perf_counter_ns()
        if mode == "checkout":
            out = store.parent / "checkout"
            subprocess.run([*engine.command(True), "checkout", pin, out], check=True,
                           stderr=log, stdout=subprocess.DEVNULL, timeout=60)
            ready = start
            finished = time.perf_counter_ns()
        else:
            reader = Snapshot if mode.startswith("snapshot") else _Stream
            view = reader(engine, pin, prefetch_packs=mode.endswith("-packs"), stats=True, timeout=30)
            try:
                ready = time.perf_counter_ns()
                if mode == "batch":
                    result = batch(view, names)
                else:
                    result = {n: view.read(n, 0, view.entries[n]["size"]) for n in names}
                finished = time.perf_counter_ns()
            finally:
                view.close()
        end = time.perf_counter_ns()
        native_ms = 1000 * (cpu(resource.RUSAGE_CHILDREN) - child)
        client_ms = 1000 * (cpu(resource.RUSAGE_SELF) - client)
        log.seek(0)
        counts = json.loads(log.read().splitlines()[-1])
        # Validation and removal of the checkout are outside all timed regions.
        if mode == "checkout":
            result = {p.relative_to(out).as_posix(): p.read_bytes() for p in out.rglob("*") if p.is_file()}
            shutil.rmtree(out)
        if result != files:
            raise ValueError(f"incorrect bytes in {mode}")
        return dict(open_ms=(ready-start)/1e6, read_or_checkout_ms=(finished-ready)/1e6,
                    total_ms=(end-start)/1e6, native_cpu_ms=native_ms, client_cpu_ms=client_ms,
                    gets=counts["gets"], get_bytes=counts["get_bytes"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin", type=Path, default=Path(os.getenv("DRIFT_BIN", ROOT / "drift")))
    parser.add_argument("--rounds", type=int, default=8)
    args = parser.parse_args()
    if args.rounds < 1:
        parser.error("expected a positive number of trials")
    binary = args.bin.resolve(strict=True)
    files = fixture()
    names = sorted(files)
    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, clear=True):
        root = Path(tmp).resolve()
        os.environ.update(PATH=os.defpath, HOME=str(root), TMPDIR=str(root))
        store, source = root / "objects", root / "source"
        for name in names:
            path = source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(files[name])
        pin = Engine(binary, store).run("push", source).decode().strip()
        results = {mode: [] for mode in MODES}
        for i in range(args.rounds):
            for mode in MODES if i % 2 == 0 else reversed(MODES):
                results[mode].append(trial(mode, binary, store, pin, names, files))
        medians = {
            mode: {k: round(statistics.median(t[k] for t in trials), 3) for k in trials[0]}
            for mode, trials in results.items()
        }
        print(json.dumps(dict(files=len(names), bytes=sum(map(len, files.values())),
                              rounds=args.rounds, medians=medians), indent=2))


if __name__ == "__main__":
    main()
