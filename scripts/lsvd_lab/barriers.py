#!/usr/bin/env python3
"""Separate per-write publication probe. Never amortize these flushes over a batch."""

import argparse
import contextlib
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from statistics import median
from time import perf_counter_ns as clock
from unittest.mock import patch

import driver
import guest
from workload import SEED, digest, initial, writes

COUNT = 32


def trace():
    for name, _, operations in writes(SEED):
        if name.startswith("spread_"):
            for offset, data in operations[:COUNT]:
                yield name, offset, data


def measure(path, root):
    objects = root / "objects"
    image = bytearray(initial())
    rows = []
    with path.open("r+b", buffering=0) as stream:
        fd = stream.fileno()
        guest.syncfs(objects)
        for label, offset, data in trace():
            before = guest.stored(objects)
            start = clock()
            written = os.pwrite(fd, data, offset)
            accepted = clock()
            if written != len(data):
                raise ValueError("short write")
            os.fsync(fd)
            published = clock()
            guest.syncfs(objects)
            end = clock()
            rows.append({
                "workload": label, "offset": offset, "bytes": written,
                "ack_ns": accepted - start, "flush_ns": published - accepted,
                "syncfs_ns": end - published, "total_ns": end - start,
                "store_growth_bytes": guest.stored(objects) - before,
            })
            image[offset:offset + len(data)] = data
            if os.pread(fd, len(data), offset) != data:
                raise ValueError("read missed acknowledged write")
        shutil.copytree(objects, root / "v" / "objects")
    return rows, digest(image)


def run_engine(root, source, library):
    def command(action, home):
        cmd = [sys.executable, driver.__file__, action, source, home]
        return [*cmd, "--lsvd", library] if library else cmd

    seed = root / "seed"
    seed.mkdir(parents=True)
    subprocess.run(command("seed", seed), check=True, timeout=90)
    shutil.copytree(seed / "objects", root / "objects")
    with guest.mounted(command("serve", root), root / "mount") as path:
        rows, expected = measure(path, root)
    if not library:
        counters = json.loads((root / "received.json").read_bytes())
        for row, counter in zip(rows, counters, strict=True):
            row.update(counter)
    subprocess.run(command("verify", root / "v"), check=True, timeout=90)
    if (root / "v/sha256").read_text() != expected:
        raise ValueError("fresh read disagrees after per-write publication")
    return {"sha256": expected, "writes": rows}


def instrument(source, root):
    """Time loopback routes on a separate replay. All reported intervals are inclusive."""
    driver.drive("seed", source, root, None)
    import astra_mount
    from bridges.cloud import origin

    samples = []
    with driver.gateway(source, root) as fs, contextlib.ExitStack() as changes:
        ops = astra_mount.Operations(fs)
        handle = ops.open("/volume", os.O_RDWR)
        timings = {}
        storage = {}

        def wrap(obj, name, key):
            fn = getattr(obj, name)

            def call(*args, **kwargs):
                label = key(*args) if callable(key) else key
                start = clock()
                try:
                    result = fn(*args, **kwargs)
                    if label == "gateway_patch":
                        _, counters = result
                        for k, value in counters.items():
                            if k.startswith("patch_") and type(value) is int:
                                storage[k] = value
                    return result
                finally:
                    timings[label] = timings.get(label, 0) + clock() - start

            changes.enter_context(patch.object(obj, name, call))

        def route(method, target, *args):
            key = target.split("?", 1)[0].split("/", 1)[0]
            return "http_" + key if key in ("head", "tree", "patch", "uploads") else "http_other"

        wrap(fs.remote, "request", route)
        wrap(fs.api, "request", route)
        wrap(fs, "_acknowledge", "acknowledge")
        wrap(fs, "_record", "record")
        wrap(origin.Origin, "patch", "gateway_patch")
        wrap(origin.Native, "run", lambda _, *args: "native_patch" if args[:1] == ("patch",)
             else "native_other")
        image = bytearray(initial())
        for label, offset, data in trace():
            timings = {}
            storage = {}
            if ops.write(None, data, offset, handle) != len(data):
                raise ValueError("short profiled write")
            start = clock()
            ops.fsync(None, 0, handle)
            local = clock()
            if not fs.synchronize(force=True):
                raise ValueError("missing profiled publication")
            samples.append({"workload": label, "local_fsync_ns": local - start,
                            "publisher_ns": clock() - local, "inclusive_ns": timings,
                            "storage": storage})
            image[offset:offset + len(data)] = data
        shutil.copytree(root / "objects", root / "v" / "objects")
        ops.release(None, handle)
    subprocess.run([sys.executable, driver.__file__, "verify", source, root / "v"],
                   check=True, timeout=90)
    if (root / "v/sha256").read_text() != digest(image):
        raise ValueError("profiled image differs")
    return samples


def run(options):
    labels = {"lsvd": options.base, "baseline": options.base}
    if options.candidate:
        labels["candidate"] = options.candidate
    results = {
        "started_utc": datetime.now(timezone.utc).isoformat(),
        "system": guest.system(), "count": COUNT, "engines": {}, "diagnostics": {},
        "binary_sha256": {
            k: hashlib.sha256((options.lsvd if k == "lsvd" else v / "drift").read_bytes()).hexdigest()
            for k, v in labels.items()
        },
    }
    with tempfile.TemporaryDirectory(dir="/tmp") as folder:
        for label, source in labels.items():
            print(f"one write per barrier, {label}", flush=True)
            rows = run_engine(Path(folder) / label, source, options.lsvd if label == "lsvd" else None)
            results["engines"][label] = rows
            print(f"{label} median total ms", flush=True)
            for kind in ("spread_4096", "spread_16384"):
                times = [row["total_ns"] for row in rows["writes"] if row["workload"] == kind]
                print(kind, round(median(times) / 1e6, 3), flush=True)
        for label, source in labels.items():
            if label == "lsvd":
                continue
            output = Path(folder) / (label + ".json")
            subprocess.run([sys.executable, __file__, "--base", source, "--instrument",
                            "--output", output], check=True, timeout=120)
            results["diagnostics"][label] = json.loads(output.read_bytes())
    return results


if __name__ == "__main__":
    os.umask(0o077)
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--base", type=lambda p: Path(p).resolve(strict=True), required=True)
    cli.add_argument("--candidate", type=lambda p: Path(p).resolve(strict=True))
    cli.add_argument("--lsvd", type=lambda p: Path(p).resolve(strict=True))
    cli.add_argument("--output", type=Path, required=True)
    cli.add_argument("--instrument", action="store_true")
    args = cli.parse_args()
    if args.instrument:
        with tempfile.TemporaryDirectory(dir="/tmp") as directory:
            result = instrument(args.base, Path(directory))
    else:
        result = run(args)
    args.output.write_text(json.dumps(result, indent=2) + "\n")
