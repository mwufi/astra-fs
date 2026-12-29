"""Paired publication-only benchmark. Run with a release drift and Blood on PATH."""

import argparse
import collections
import json
import math
import os
import platform
import shutil
import subprocess
import tempfile
from pathlib import Path

from fixture import generate, verify

LAB = Path(__file__).resolve().parent


def build(root):
    # Import the real native store, including CAS, without adding a dependency
    # or a workspace manifest to the production package.
    lab, store = root / "lab", root / "v1/store"
    lab.mkdir()
    store.mkdir(parents=True)
    shutil.copyfile(LAB.parents[1] / "store/store.blood", store / "store.blood")
    for name in ("log.blood", "checkpoint.blood", "recovery.blood", "input.blood"):
        shutil.copyfile(LAB / name, lab / name)
    shutil.copyfile(LAB / "bench.blood.in", lab / "main.blood")
    (root / "workspace.blood").write_text(
        'Workspace { members: ["lab", "v1"], toolchain: "0.0.25" }\n'
    )
    (store.parent / "package.blood").write_text('Package { name: "drift" }\n')
    (lab / "package.blood").write_text(
        'Package { name: "durablelog", entry: "durablelog.main", '
        'deps: [Dep { name: "drift" }], ffi: Ffi {} }\n'
    )
    for args in (["check"], ["build", "--release", "durablelog.main", "-o", "paired"]):
        subprocess.run(["blood", *args], cwd=root, check=True, stdout=subprocess.DEVNULL)
    return root / "paired"


def distribution(ns):
    values = sorted(ns)
    return {label: round(values[math.ceil(len(values) * p / 100) - 1] / 1e6, 4)
            for label, p in (("p50", 50), ("p95", 95), ("p99", 99), ("max", 100))}


def trace_counts(path, count):
    # stdout markers delimit setup, seed, pairs, then verification.
    groups, group = [], collections.Counter()
    for line in path.read_text(errors="replace").splitlines():
        if line.startswith("write(1<"):
            groups.append(group)
            group = collections.Counter()
        elif line.startswith(("fsync(", "fdatasync(")):
            if not line.endswith("= 0"):
                raise ValueError(f"failed barrier {line}")
            if "/log/main.wal>" in line:
                group["log"] += 1
            elif "/v1/" in line or "/v1>" in line:
                group["v1"] += 1
            else:
                group["other"] += 1
    if len(groups) != count + 3:
        raise ValueError("missing trace markers")
    pairs = groups[2:-1]
    if any(g["log"] != 1 or g["v1"] < 8 or g["other"] for g in pairs):
        raise ValueError(f"unexpected fsync counts {pairs}")
    return {name: dict(collections.Counter(g[name] for g in pairs)) for name in ("v1", "log")}


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def provision(root):
    # An existing store can have every HH prefix already. Make directory
    # entries durable before the trial, as the native mkdir path would.
    for kind in ("packs", "pages", "commits"):
        parent = root / kind
        parent.mkdir()
        for prefix in range(256):
            (parent / f"{prefix:02x}").mkdir()
    (root / "refs").mkdir()
    for path in (root / "packs", root / "pages", root / "commits", root):
        sync_dir(path)


def trial(binary, drift, fixture, count, reverse, provisioned, trace=False):
    with tempfile.TemporaryDirectory(dir=binary.parent) as name:
        target = Path(name)
        for store in ("log", "v1"):
            (target / store).mkdir(mode=0o700)
        # Both stores require already-durable root directories.
        sync_dir(target)
        sync_dir(target.parent)
        if provisioned:
            provision(target / "v1")
        args = [binary, fixture, target, "reverse" if reverse else "forward"]
        if trace:
            args = ["strace", "-yy", "-s", "16", "-e", "trace=fsync,fdatasync,write",
                    "-o", target / "trace", *args]
        output = subprocess.check_output(args, text=True)
        init, seed, *samples, reopen = map(json.loads, output.splitlines())
        if seed["step"] != 0 or [s["step"] for s in samples] != list(range(1, count + 1)):
            raise ValueError("missing measurements")
        log_size = (target / "log/main.wal").stat().st_size
        if 4096 + seed["log_bytes"] + sum(s["log_bytes"] for s in samples) != log_size:
            raise ValueError("unexpected log length")
        verify(drift, fixture, target / "v1")
        if trace:
            return trace_counts(target / "trace", count)
        return dict(init=init, seed=seed, samples=samples, reopen=reopen)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--drift", required=True, type=Path)
    parser.add_argument("--edits", type=int, default=128)
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--provisioned", action="store_true", help="precreate all v1 object prefixes")
    parser.add_argument("--trace", action="store_true", help="also count barriers with Linux strace")
    parser.add_argument("--raw", type=Path, help="write all samples to a new JSON file")
    args = parser.parse_args()
    if not 1 <= args.edits <= 512 or args.runs < 1:
        parser.error("use 1..512 edits and at least one run")
    drift = args.drift.resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="durablelog-") as name:
        root = Path(name)
        sync_dir(root.parent)
        binary = build(root)
        fixture = root / "fixture"
        fixture.mkdir()
        generate(drift, fixture, args.edits)
        runs = [trial(binary, drift, fixture, args.edits, i % 2, args.provisioned)
                for i in range(args.runs)]
        steps = [s for r in runs for s in r["samples"]]
        one = runs[0]["samples"]
        payload = sum(s["payload"] for s in one)
        result = dict(
            system=f"{platform.system()} {platform.machine()}", edits=args.edits, runs=args.runs,
            provisioned=args.provisioned,
            v1_ms=distribution(s["v1_ns"] for s in steps),
            log_ms=distribution(s["log_ns"] for s in steps),
            seed_payload=runs[0]["seed"]["payload"],
            v1_growth=payload, v1_written=payload + 64 * args.edits,
            log_growth_and_written=sum(s["log_bytes"] for s in one),
        )
        for name in ("connect_ns", "init_ns", "head_ns", "replay_ns"):
            result[name[:-3] + "_ms"] = [
                round(r["init" if name in r["init"] else "reopen"][name] / 1e6, 4) for r in runs
            ]
        if args.trace:
            result["sync_count_histograms"] = trial(
                binary, drift, fixture, args.edits, False, args.provisioned, trace=True
            )
        if args.raw:
            with args.raw.open("x") as out:
                json.dump(dict(summary=result, trials=runs), out, indent=2)
        print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
