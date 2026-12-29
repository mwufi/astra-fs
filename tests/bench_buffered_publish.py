"""Measure durable Linux adapter saves through acknowledgement and shutdown.

    old=$(mktemp -d)
    git archive 2dbb974 bridges/astra_live.py mac/Drive/journal.py | tar xf - -C "$old"
    python3 -IB tests/bench_buffered_publish.py --baseline "$old" --repeat 9

Each trial uses a new journal and a disposable loopback reference gateway.
Use --bin /path/to/drift for the native engine. Timings are per-trial medians.
Only fixture setup, instrumentation and independent verification are untimed.
Total covers file open through shutdown. Cold also includes filesystem startup.
Publication includes HTTP, intent, receipt handling, retirement and checkpoint.
Client times exclude HTTP. CPU times measure only the calling thread.
For a single O_SYNC write and subsequent explicit fsync:

    git archive 6566ee5 bridges/astra_live.py mac/Drive/{journal,filesystem}.py | tar xf - -C "$old"
    python3 -IB tests/bench_buffered_publish.py --single --baseline "$old" --repeat 41
"""

import argparse
import contextlib
import hashlib
import io
import json
import os
import random
import statistics
import sys
import tempfile
from pathlib import Path
from time import perf_counter_ns, thread_time_ns
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "tests")]
import astra_mount
from drive_contention import astra, check, service


def backend(folder):
    paths = [str(folder / "mac/Drive"), str(folder / "bridges"), *sys.path]
    with patch.dict(sys.modules), patch.object(sys, "path", paths):
        for module in ("journal", "filesystem", "astra_live"):
            sys.modules.pop(module, None)
        from astra_live import FileSystem
        return FileSystem


def workload(size, count, new):
    rng = random.Random(5781)
    original = b"" if new else rng.randbytes(2 * count * size)
    model = bytearray(original)
    positions = list(range(count))
    if not new:
        rng.shuffle(positions)
    writes = []
    for i in positions:
        offset = i * size * (1 if new else 2)
        data = rng.randbytes(size)
        writes.append((offset, data))
        model[offset:offset + size] = data
    return original, writes, model


def instrument(stack, obj, name, elapsed, *, label=None):
    method = getattr(obj, name)

    def timed(*args, **kwargs):
        key = label(*args, **kwargs) if label else name
        start = perf_counter_ns()
        try:
            return method(*args, **kwargs)
        finally:
            elapsed[key] = elapsed.get(key, 0) + perf_counter_ns() - start

    stack.enter_context(patch.object(obj, name, timed))


def trial(drive, binary, original, writes, expected, *, sync=False):
    with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
        home = Path(tmp).resolve()
        url = stack.enter_context(service(home, ["client"], binary))
        token = (home / "keys/client.token").read_text().strip()
        api = astra.Gateway.session(url, token)
        stack.callback(api.close)
        if original:
            payload = {"branch": "main", "base": api.head("main"), "message": "Seed fixture",
                       "path": "sample", "size": len(original), "sha256": hashlib.sha256(original).hexdigest()}
            astra.transfer(api, io.BytesIO(original), payload, lambda: None)

        loading = {}
        instrument(stack, api, "request", loading)
        opening = perf_counter_ns()
        fs = drive(api, "main", home / "journal")
        ops = astra_mount.Operations(fs)
        opened = perf_counter_ns()
        handles = stack.enter_context(contextlib.ExitStack())
        handles.callback(fs.close)
        handles.callback(ops.close)
        init_client = opened - opening - loading["request"]
        db = fs.journal.db
        for pragma, value in [("journal_mode", "wal"), ("synchronous", 2), ("fullfsync", 1)]:
            check(db.execute("PRAGMA " + pragma).fetchone() == (value,), pragma)
        elapsed = {}
        instrument(stack, fs.remote, "request", elapsed)
        instrument(stack, fs, "_record", elapsed,
                   label=lambda attempt, **_: "receipt" if attempt.commit else "intent")
        instrument(stack, fs, "_acknowledge", elapsed)
        instrument(stack, fs.journal, "reclaim", elapsed)
        changes = db.total_changes
        flags = os.O_RDWR | (os.O_SYNC if sync else 0)
        cpu = thread_time_ns()
        start = perf_counter_ns()
        fd = ops.open("/sample", flags) if original else ops.create("/sample", 0o644, flags)
        opened_file = perf_counter_ns()
        for offset, data in writes:
            check(ops.write(None, data, offset, fd) == len(data), "short write")
        barrier = perf_counter_ns()
        ops.fsync(None, 0, fd)
        stable = perf_counter_ns()
        ops.flush(None, fd)
        ops.release(None, fd)
        saved = perf_counter_ns()
        local_cpu = thread_time_ns() - cpu
        changed = db.total_changes - changes
        check(not db.in_transaction and fs.status()["pending"] == 1, "missing durable save")
        cpu = thread_time_ns()
        publication = perf_counter_ns()
        check(fs.synchronize(force=True), "missing publication")
        published = perf_counter_ns()
        publish_cpu = thread_time_ns() - cpu
        reclaim = elapsed["reclaim"]
        check(not fs.status()["pending"] and not list(fs.journal.attempts()), "unsettled receipt")
        closing = perf_counter_ns()
        handles.close()
        closed = perf_counter_ns()

        with contextlib.closing(astra.Gateway.session(url, token)) as reader:
            out = io.BytesIO()
            reader.read(reader.head("main"), "sample", out, len(expected), 0, len(expected))
            check(out.getvalue() == expected, "published bytes differ")
        total = saved - start + published - publication + closed - closing
        return dict(open_ms=opened - opening, init_client_ms=init_client,
                    local_ms=saved - start, local_cpu_ms=local_cpu, fsync_ms=stable - barrier,
                    write_ms=barrier - opened_file, publish_ms=published - publication,
                    receipts_ms=elapsed["intent"] + elapsed["receipt"],
                    intent_ms=elapsed["intent"], receipt_ms=elapsed["receipt"],
                    settle_ms=elapsed["_acknowledge"] - reclaim,
                    http_ms=elapsed["request"], publish_client_ms=published - publication - elapsed["request"],
                    publish_cpu_ms=publish_cpu, reclaim_ms=reclaim, close_ms=closed - closing,
                    total_ms=total, cold_ms=total + opened - opening, changed_rows=changed)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--bin", type=Path, help="trusted local drift executable")
    parser.add_argument("--repeat", type=int, default=7)
    parser.add_argument("--samples", action="store_true", help="also emit each individual trial")
    parser.add_argument("--single", action="store_true", help="one synchronous 4 KiB edit and create")
    args = parser.parse_args()
    if args.repeat < 1:
        parser.error("at least one trial required")
    drives = {"current": backend(ROOT)}
    if args.baseline:
        required = ["mac/Drive/journal.py", "bridges/astra_live.py"]
        if args.single:
            required.append("mac/Drive/filesystem.py")
        for name in required:
            if not (args.baseline / name).is_file():
                parser.error(f"missing baseline {name}")
        drives["baseline"] = backend(args.baseline.resolve())
    cases = [("patch4k", 4096, 192, False), ("patch16k", 16384, 48, False), ("create", 4096, 256, True)]
    if args.single:
        cases = [("sync_patch", 4096, 1, False), ("sync_create", 4096, 1, True)]
    for case, size, count, new in cases:
        inputs = workload(size, count, new)
        results = {name: [] for name in drives}
        for i in range(args.repeat):
            for name in (drives if i % 2 else reversed(drives)):
                with contextlib.redirect_stderr(io.StringIO()):
                    sample = trial(drives[name], args.bin, *inputs, sync=args.single)
                values = {k: v / 1e6 if k.endswith("_ms") else v for k, v in sample.items()}
                results[name].append(values)
                if args.samples:
                    print(json.dumps(dict(case=case, version=name, trial=i + 1, **values)), flush=True)
        for name, samples in results.items():
            values = {k: round(statistics.median(s[k] for s in samples), 3) for k in samples[0]}
            print(json.dumps(dict(case=case, version=name, engine="native" if args.bin else "reference",
                                  writes=count, size=size, trials=args.repeat, **values)), flush=True)


if __name__ == "__main__":
    main()
