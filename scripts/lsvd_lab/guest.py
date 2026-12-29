#!/usr/bin/env python3
"""Run identical QD1 pread/pwrite calls through two direct-I/O libfuse mounts."""

import argparse
import contextlib
import ctypes
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter_ns as clock

from workload import SEED, SIZE, digest, initial, metrics, order, reads, writes

HERE = Path(__file__).resolve().parent


def syncfs(store):
    libc = ctypes.CDLL(None, use_errno=True)
    fd = os.open(store, os.O_RDONLY | os.O_DIRECTORY)
    try:
        if libc.syncfs(fd):
            raise OSError(ctypes.get_errno(), "syncfs failed")
    finally:
        os.close(fd)


def stored(store):
    return sum(f.stat().st_size for f in store.rglob("*") if f.is_file())


@contextlib.contextmanager
def mounted(cmd, point):
    point.mkdir()
    child = subprocess.Popen(cmd)
    try:
        deadline = time.monotonic() + 45
        while child.poll() is None and time.monotonic() < deadline:
            if os.path.ismount(point):
                break
            time.sleep(.025)
        else:
            raise RuntimeError("FUSE did not start")
        yield point / "volume"
    finally:
        try:
            if os.path.ismount(point):
                subprocess.run(["fusermount3", "-u", point], check=True, timeout=20)
            if child.wait(30):
                raise RuntimeError(f"FUSE process failed with code {child.returncode}")
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()
            if os.path.ismount(point):
                subprocess.run(["fusermount3", "-uz", point], check=True, timeout=10)


def exercise(fd, store, seed, snapshot):
    reference = bytearray(initial())
    results = {}
    if os.fstat(fd).st_size != SIZE:
        raise ValueError("volume size changed")
    for name, block, points in reads(seed):
        samples, returned = [], []
        start = clock()
        for offset in points:
            begin = clock()
            data = os.pread(fd, block, offset)
            samples.append(clock() - begin)
            returned.append(data)
        results[name] = metrics(samples, clock() - start, block)
        for offset, data in zip(points, returned, strict=True):
            if data != reference[offset:offset + block]:
                raise ValueError(f"incorrect read at {offset}")

    for name, block, operations in writes(seed):
        syncfs(store)  # Exclude dirty files left by the previous verification copy.
        samples = []
        before = stored(store)
        start = clock()
        for offset, data in operations:
            begin = clock()
            written = os.pwrite(fd, data, offset)
            samples.append(clock() - begin)
            if written != block:
                raise ValueError(f"short write at {offset}")
        accepted = clock()
        # fsync in these adapters publishes this batch, then the lab applies a
        # common guest-filesystem barrier including both object and cache files.
        os.fsync(fd)
        flushed = clock()
        syncfs(store)
        end = clock()
        results[name] = {
            **metrics(samples, accepted - start, block),
            "flush_ns": flushed - accepted, "syncfs_ns": end - flushed,
            "published_ns": end - start,
            "store_growth_bytes": stored(store) - before,
        }
        for offset, data in operations:
            reference[offset:offset + len(data)] = data
        snapshot(name, digest(reference))
        for offset, _ in (operations[0], operations[-1]):
            if os.pread(fd, block, offset) != reference[offset:offset + block]:
                raise ValueError(f"stale read after {name}")
    return results


def trial(scratch, source, seed_root, seed, library):
    def command(mode, home):
        base = [sys.executable, HERE / "driver.py", mode, source, home]
        return [*base, "--lsvd", library] if library else base

    if not seed_root.exists():
        seed_root.mkdir()
        subprocess.run(command("seed", seed_root), check=True, timeout=120)
    with tempfile.TemporaryDirectory(dir=scratch) as directory:
        home = Path(directory)
        store = home / "objects"
        shutil.copytree(seed_root / "objects", store)
        copies = {}

        def snapshot(name, expected):
            # Only backing objects, before close. Each barrier must stand alone.
            path = home / f"v{len(copies)}"
            path.mkdir()
            shutil.copytree(store, path / "objects")
            copies[name] = (path, expected)

        with mounted(command("serve", home), home / "mount") as volume:
            fd = os.open(volume, os.O_RDWR)
            try:
                syncfs(store)
                results = exercise(fd, store, seed, snapshot)
            finally:
                os.close(fd)
        if not library:
            received = json.loads((home / "received.json").read_text())
            for name, row in zip((k for k, _, _ in writes(seed)), received, strict=True):
                results[name].update(row)
        checks = {}
        for name, (path, expected) in copies.items():
            subprocess.run(command("verify", path), check=True, timeout=180)
            checks[name] = (path / "sha256").read_text()
            if checks[name] != expected:
                raise ValueError(f"published content mismatch after {name}")
        return {"seed": seed, "sha256": checks, "workloads": results}


def system():
    model = next(
        line.split(":", 1)[1].strip() for line in Path("/proc/cpuinfo").read_text().splitlines()
        if line.startswith("model name")
    )
    return {
        "kernel": platform.release(), "cpu": model, "vcpus": os.cpu_count(),
        "python": platform.python_version(),
        "fuse": subprocess.check_output(["fusermount3", "--version"], text=True).strip(),
        "filesystem": subprocess.check_output(["findmnt", "-n", "-o", "FSTYPE", "-T", "/tmp"], text=True).strip(),
    }


def run(args):
    labels = {"lsvd": args.base, "baseline": args.base}
    if args.candidate:
        labels["candidate"] = args.candidate
    binaries = {
        key: hashlib.sha256((args.lsvd if key == "lsvd" else root / "drift").read_bytes()).hexdigest()
        for key, root in labels.items()
    }
    results = {
        "started_utc": datetime.now(timezone.utc).isoformat(), "system": system(),
        "binary_sha256": binaries, "image_bytes": SIZE, "trials": [],
    }
    with tempfile.TemporaryDirectory(dir="/tmp") as root:
        scratch = Path(root)
        for i, batch in enumerate(order(labels, args.rounds)):
            for label in batch:
                print(f"round {i + 1} {label}", flush=True)
                row = trial(
                    scratch, labels[label], scratch / label, SEED + i,
                    args.lsvd if label == "lsvd" else None,
                )
                print({k: round(v["wall_ns"] / 1e6, 2) for k, v in row["workloads"].items()}, flush=True)
                results["trials"].append({"engine": label, **row})
                args.output.write_text(json.dumps(results, indent=2) + "\n")


if __name__ == "__main__":
    os.umask(0o077)
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--base", type=lambda p: Path(p).resolve(strict=True), required=True)
    cli.add_argument("--candidate", type=lambda p: Path(p).resolve(strict=True))
    cli.add_argument("--lsvd", type=lambda p: Path(p).resolve(strict=True), required=True)
    cli.add_argument("--rounds", type=int, choices=range(1, 13), default=6)
    cli.add_argument("--output", type=Path, required=True)
    run(cli.parse_args())
