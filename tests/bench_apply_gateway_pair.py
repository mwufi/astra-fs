"""Pair complete 10k-file local gateway edits on two pinned Blood builds.

The measured interval is one guarded Sync.once pass after a synthetic project
has been seeded and verified. Each arm gets a fresh local APFS store, working
folder and loopback gateway. Setup, local save, polling, and peer verification
are excluded. The two edits in each arm expose first-edit page churn separately
from steady-state behavior. Nested phase timers must not be added together.

python3 -IB tests/bench_apply_gateway_pair.py --old /pinned/drift --new /candidate/drift --rounds 20
"""

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
HARNESS = ROOT / "mac/Local/bench_working_scale.py"
FIELDS = ("total_ms", "scan_ms", "ledger_ms", "tree_ms", "publish_ms", "commit_ack_ms")


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def percentiles(values):
    ordered = sorted(values)
    return {"p50": round(statistics.median(ordered), 3),
            "p95": ordered[math.ceil(.95 * len(ordered)) - 1]}


def run(binary, seconds):
    with tempfile.TemporaryDirectory(prefix="astra-gateway-pair-") as home:
        env = os.environ.copy()
        env.update(HOME=home, TMPDIR=home, DRIFT_BIN=str(binary))
        cmd = [sys.executable, "-IB", str(HARNESS), "--files", "10000", "--seed-local",
               "--profile-publish", "--seconds", str(seconds)]
        result = subprocess.run(cmd, cwd=ROOT, env=env, capture_output=True,
                                timeout=seconds + 15)
        if result.returncode:
            raise RuntimeError(f"gateway fixture failed ({result.returncode}): "
                               + result.stderr.decode(errors="replace")[-1200:])
        report = json.loads(result.stdout)
    if report["files"] != 10_000 or not report["seeded"] or report["meter"]["upload_bytes"] != 2048:
        raise AssertionError("unexpected fixture or uploaded bytes")
    phases = {}
    for name in ("edit", "second_edit"):
        phase = report["phases"][name]
        native = phase["native_apply"]
        phases[name] = {key: phase.get(key, 0) for key in FIELDS}
        phases[name].update(
            native_apply_ms=native["wall_ms"], native_gets=native["gets"],
            native_puts=native["puts"], changed_page_ids=native["changed_page_ids"],
            scan_entries=phase["scan_entries"], tree_bytes=phase["tree_bytes"],
            upload_bytes=report["meter"]["upload_bytes"] // 2,
        )
        if phases[name]["scan_entries"] != 10_101 or phases[name]["upload_bytes"] != 1024:
            raise AssertionError("unexpected edit scope")
    return phases


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--old", type=Path, required=True)
    parser.add_argument("--new", type=Path, required=True)
    parser.add_argument("--rounds", type=int, default=20)
    parser.add_argument("--seconds-per-run", type=int, default=30)
    args = parser.parse_args()
    if not 2 <= args.rounds <= 40 or not 10 <= args.seconds_per_run <= 120:
        parser.error("choose 2–40 pairs and 10–120 seconds per run")
    binaries = {key: getattr(args, key).resolve(strict=True) for key in ("old", "new")}
    hashes = {key: digest(path) for key, path in binaries.items()}
    if hashes["old"] == hashes["new"]:
        parser.error("supply distinct executable builds")
    rows = []
    started = time.perf_counter()
    for index in range(args.rounds):
        pair = {}
        order = ("old", "new") if index % 2 == 0 else ("new", "old")
        for arm in order:
            pair[arm] = run(binaries[arm], args.seconds_per_run)
        rows.append(pair)
        print(f"pair {index+1}/{args.rounds}: first edit old="
              f"{pair['old']['edit']['total_ms']:.3f} ms new="
              f"{pair['new']['edit']['total_ms']:.3f} ms", file=sys.stderr, flush=True)
    if hashes != {key: digest(path) for key, path in binaries.items()}:
        raise AssertionError("executable changed during measurement")
    summary = {}
    for arm in ("old", "new"):
        summary[arm] = {}
        for phase in ("edit", "second_edit"):
            summary[arm][phase] = {key: percentiles([row[arm][phase][key] for row in rows])
                                    for key in (*FIELDS, "native_apply_ms")}
            summary[arm][phase]["native_puts"] = sorted({row[arm][phase]["native_puts"]
                                                          for row in rows})
            summary[arm][phase]["changed_page_ids"] = sorted({
                row[arm][phase]["changed_page_ids"] for row in rows})
    print(json.dumps({
        "workload": "fresh 10,000-file project per arm, 1 KiB edit, local APFS + loopback gateway",
        "scope": "Sync.once only; excludes fixture setup, local save, polling, peer verification, and WAN",
        "timer_note": "scan and ledger are per pass; native apply is nested in commit ACK, and tree refresh in publish",
        "platform": [sys.platform, os.uname().machine],
        "executable_sha256": hashes, "paired_rounds": args.rounds,
        "elapsed_seconds": round(time.perf_counter() - started, 3),
        "summary": summary, "pairs": rows,
    }, indent=2))


if __name__ == "__main__":
    main()
