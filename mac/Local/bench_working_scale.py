"""Measure the guarded APFS sync worker with a native loopback gateway and local store.

DRIFT_BIN=/path/to/drift python3 -IB mac/Local/bench_working_scale.py --files 1000
Repeat with --files 10000. Add --seed-local to measure steady state without
timing hydration. For 100000 files allow --disk-mib 1024 --seconds 300.
--profile-publish compares the first edit on a Python-packed tree with a
second edit on the resulting native tree. Blood --stats counts logical I/O
including the ref and commit. Page comparison runs after each timed pass.
Use a private local APFS TMPDIR. No mounts, app, external services or user files.

Each run starts with a new synthetic repository. Timers cover Sync.once and
exclude setup, the desktop poll delay, local save and peer verification.
Nested times overlap (publish includes commit ACK and tree refresh). Ledger
time covers baseline reads, path validation and JSON decoding. SQLite commit
time covers exit from active transactions, including WAL synchronization.
Omitted counters are zero. The first post-install scan may rehash all bytes.
Disk guard uses an upfront estimate and samples volume free space every 256
checkpoints. The time limit interrupts work and allows cleanup to finish.
"""

import argparse
from collections import Counter
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import resource
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch
import zlib

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
import test_gateway_small as small
from scripts import astra, astra_sync as sync

MIB = 1 << 20
SIZE = 1024
EDIT = b"export const updated = true;\n".ljust(SIZE)


def check(ok, detail):
    if not ok:
        raise AssertionError(detail)


def files(count):
    for i in range(count):
        name = f"src/pkg-{i // 100:04d}/module-{i:06d}.ts"
        yield name, f"export const id = {i};\n".encode().ljust(SIZE)


def fixture_entries(repo, count, budget):
    pack = small.Packer({}, repo.io.put)
    entries = {}
    for name, data in files(count):
        budget()
        for parent in sync.ancestors(name):
            entries.setdefault(parent, dict(kind="dir", mode=0o700, mtime=0))
        entries[name] = small.file(pack.add(data))
    pack.flush()
    return entries


def prepare(lab, count, budget):
    return lab.publish(fixture_entries(lab.repo, count, budget))


def seed(worker, api, count, pin, budget):
    # Optional steady-state fixture only. Never infer a fast initial install
    # from this mode. Build real stamps with Folder.scan and verify both sides.
    for name, data in files(count):
        budget()
        path = worker.folder.work / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_bytes(data)
    worker.tree = api.tree(pin)
    remote = sync.remote_files(worker.tree, "")[0]
    local, _ = worker.folder.scan({}, None)
    check(remote.keys() == local.keys(), "fixture tree differs")
    with worker.ledger.db:
        worker.ledger.put("binding", worker.folder.binding)
        worker.ledger.put("trusted_head", pin)
        for name, data in files(count):
            digest = hashlib.sha256(data).digest()
            cid = hashlib.sha256(b"astra-content-v1\0" + digest + len(data).to_bytes(8, "big"))
            check(local[name]["sha"] == digest.hex() and remote[name]["id"] == cid.hexdigest(),
                  "fixture bytes differ")
        for name, row in local.items():
            worker.remember(name, row, remote[name])


def measure(worker, api, *, probe=False):
    metrics = Counter()
    ledger = worker.ledger
    db = ledger.db
    before = db.total_changes
    request, write = api.request, sync.Digest.write

    class Transactions:
        def __getattr__(self, key):
            return getattr(db, key)

        def __enter__(self):
            return db.__enter__()

        def __exit__(self, *exc):
            if exc[0] is not None or not db.in_transaction:
                return db.__exit__(*exc)
            start = time.perf_counter_ns()
            result = db.__exit__(*exc)
            metrics["sqlite_commit_ms"] += time.perf_counter_ns() - start
            metrics["sqlite_commits"] += 1
            return result

    def record(method, target, **kwargs):
        start = time.perf_counter_ns()
        reply, body = request(method, target, **kwargs)
        if target.endswith("/commit"):
            metrics["commit_ack_ms"] += time.perf_counter_ns() - start
        route = target.partition("?")[0].split("/")[0]
        metrics[route + "_requests"] += 1
        if route == "tree":
            metrics["tree_bytes"] += len(body)
        return reply, body

    def hashed(sink, data):
        metrics["scan_bytes_hashed"] += len(data)
        return write(sink, data)

    def timed(obj, name, label):
        original = getattr(obj, name)

        def run(*args, **kwargs):
            if (name == "rows" and args[0] != "F") or (name == "publish" and not args[0]):
                return original(*args, **kwargs)
            start = time.perf_counter_ns()
            if name == "scan":
                with patch.object(sync.Digest, "write", hashed):
                    result = original(*args, **kwargs)
                metrics["scan_entries"] += len(result[0])
            else:
                result = original(*args, **kwargs)
            if name == "rows":
                metrics["baseline_rows"] += len(result)
            metrics[label] += time.perf_counter_ns() - start
            return result

        return patch.object(obj, name, run)

    with (patch.object(api, "request", record), patch.object(ledger, "db", Transactions()),
          timed(worker.folder, "scan", "scan_ms"), timed(ledger, "rows", "ledger_ms"),
          timed(api, "tree", "tree_ms"), timed(worker, "publish", "publish_ms")):
        start = time.perf_counter_ns()
        result = worker.once(api, probe=probe)
        metrics["total_ms"] = time.perf_counter_ns() - start
    metrics["sqlite_changes"] = db.total_changes - before
    for key in metrics:
        if key.endswith("_ms"):
            metrics[key] = round(metrics[key] / 1e6, 3)
    return result, dict(metrics)


def observe_apply(engine, profile):
    # Keep the actual gateway process launch, timeout and exit-code handling.
    # Capture only this serial apply's --stats instead of discarding stderr.
    run, spawn = engine.run, subprocess.Popen

    def observed(cmd, *args, **opts):
        if cmd != "apply":
            return run(cmd, *args, **opts)
        check(not profile, "multiple native applies for one edit")
        with tempfile.TemporaryFile() as log:
            def launch(argv, **kwargs):
                return spawn(argv, **(kwargs | {"stderr": log}))

            with patch.object(subprocess, "Popen", launch):
                cpu = resource.getrusage(resource.RUSAGE_CHILDREN)
                start = time.perf_counter_ns()
                raw = run(cmd, *args, **(opts | {"stats": True}))
                elapsed = time.perf_counter_ns() - start
                end = resource.getrusage(resource.RUSAGE_CHILDREN)
            log.seek(0)
            profile.update(json.load(log), wall_ms=round(elapsed / 1e6, 3),
                           user_ms=round(1000 * (end.ru_utime - cpu.ru_utime), 3),
                           system_ms=round(1000 * (end.ru_stime - cpu.ru_stime), 3))
            return raw

    return patch.object(engine, "run", observed)


def compare_pages(repo, base, tip):
    old = dict(repo.snapshot(base).commit["pages"])
    commit = repo.snapshot(tip).commit
    new = dict(commit["pages"])
    check(commit["parents"] == [base] and old.keys() == new.keys(), "unexpected tree layout")
    changed = [k for k in old if old[k] != new[k]]

    def decoded(key):
        return zlib.decompress(repo.origin("pages", key))

    same = sum(decoded(old[k]) == decoded(new[k]) for k in changed)
    check(len(changed) == same + 1, "edit changed unrelated metadata")
    return dict(base_pages=len(old), changed_page_ids=len(changed), identical_json=same)


def benchmark(args, budget):
    lab = small.SmallGateway()
    with contextlib.ExitStack() as stack:
        lab.addCleanup = stack.callback
        lab.setUp()
        pin = prepare(lab, args.files, budget)
        stack.enter_context(lab.serve())
        url = f"http://127.0.0.1:{lab.server.server_port}"
        token = (lab.root / "tokens/agent.token").read_text().strip()
        peer = stack.enter_context(contextlib.closing(astra.Gateway.session(url, token)))
        work = lab.root / "project"
        opts = sync.arguments([str(work), "--state-dir", str(lab.root / "ledger")])
        opts.max_file_bytes = 32 << 20
        folder = stack.enter_context(sync.workspace(
            opts, url, pipe_token=True, local_wal=True, guard_open_files=True))
        worker = sync.Sync(opts, folder, batch_small=True, checkpoint=budget)
        phases = {}
        if args.seed_local:
            seed(worker, peer, args.files, pin, budget)
        edit = next(files(args.files))[0]
        initial = [] if args.seed_local else ["hydrate", "settle"]
        edits = {"edit": EDIT}
        if args.profile_publish:
            edits["second_edit"] = EDIT.replace(b"true", b"null")
        published = {}
        for phase in initial + ["clean", "probe", *edits]:
            if phase in edits:
                tmp = work / ".save"
                tmp.write_bytes(edits[phase])
                tmp.replace(work / edit)
            with contextlib.ExitStack() as step:
                api = step.enter_context(contextlib.closing(astra.Gateway.session(url, token)))
                api.read_timeout, api.read_attempts = 12, 1
                native = {}
                if args.profile_publish and phase in edits:
                    step.enter_context(observe_apply(lab.server.origin.engine, native))
                result, phases[phase] = measure(worker, api, probe=phase == "probe")
            if phase == "probe":
                check(result is None, "quiet probe performed reconciliation")
                continue
            check(result["downloaded"] == (args.files if phase == "hydrate" else 0)
                  and result["uploaded"] == int(phase in edits)
                  and not any(result[k] for k in ("deleted_local", "deleted_remote", "skipped",
                                                  "conflicts", "renamed", "busy") if k in result),
                  "unexpected reconciliation")
            check((result["commit"] != pin) == (phase in edits), "wrong branch update")
            if phase in edits:
                if args.profile_publish:
                    check(native, "missing native apply")
                    native.update(compare_pages(lab.repo, pin, result["commit"]))
                    phases[phase]["native_apply"] = native
                pin = result["commit"]
                published[pin] = edits[phase]
        meter = peer.json("meter")
        check(meter["file_bytes"] == (0 if args.seed_local else args.files * SIZE)
              and meter["upload_bytes"] == SIZE * len(edits), "unexpected file traffic")
        check(peer.head("main") == pin, "unconfirmed revision")
        for tip, payload in published.items():
            data = io.BytesIO()
            peer.read(tip, edit, data, SIZE)
            check(data.getvalue() == payload, "peer read mismatch")
        for name, expected in files(args.files):
            budget()
            check((work / name).read_bytes() == (published[pin] if name == edit else expected), name)
        return dict(files=args.files, bytes_each=SIZE, seeded=args.seed_local,
                    engine="native-local", journal="wal-full", phases=phases, meter=meter)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--files", type=int, choices=(100, 1000, 10000, 100000), default=1000)
    parser.add_argument("--seed-local", action="store_true")
    parser.add_argument("--profile-publish", action="store_true")
    parser.add_argument("--disk-mib", type=int, default=140)
    parser.add_argument("--seconds", type=int, default=30)
    args = parser.parse_args()
    if sys.platform != "darwin" or not os.getenv("DRIFT_BIN"):
        parser.error("requires macOS with DRIFT_BIN set to a trusted local native engine")
    if not 1 <= args.seconds <= 300 or not 1 <= args.disk_mib <= 1024:
        parser.error("allow 1–300 seconds and 1–1024 MiB")
    tmp = tempfile.gettempdir()
    free = shutil.disk_usage(tmp).free
    limit = args.disk_mib * MIB
    # One 4 KiB APFS allocation per file plus pack, ledger, metadata and slack.
    if args.files * 8192 + 32 * MIB > limit or free < limit + 512 * MIB:
        parser.error("insufficient disk budget or free space")
    checks = 0

    def budget():
        nonlocal checks
        checks += 1
        if checks % 256 == 0 and shutil.disk_usage(tmp).free < free - limit:
            raise SystemExit("volume free-space budget exceeded")

    def expired(*_):
        raise SystemExit("benchmark timed out")

    signal.signal(signal.SIGALRM, expired)
    with tempfile.TemporaryDirectory(prefix="astra-scale-") as scratch, \
            patch.object(tempfile, "tempdir", scratch):
        signal.alarm(args.seconds)
        try:
            with contextlib.redirect_stderr(io.StringIO()):
                result = benchmark(args, budget)
        finally:
            signal.alarm(0)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
