"""Compare pinned kernel readers with fresh caches. Optional trusted test prefix."""

import argparse
import collections
import json
import os
import platform
import random
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

from build_fixture import HERE, SEED, build, catalog, elapsed, fixture

MODES = {"legacy": ["--legacy-reader"], "stream": [], "packs": ["--prefetch-packs"]}


def trial(root, binary, env, mode, check, read_first):
    mnt = root / "mnt"
    cmd = [
        sys.executable,
        HERE / "bridges/mount.py",
        "--bin",
        binary,
        "--store",
        env["DRIFT_STORE"],
        "mount",
        "main",
        mnt,
        "--stats",
        *MODES[mode],
    ]
    with tempfile.TemporaryFile() as log:
        start = time.perf_counter()
        proc = subprocess.Popen(cmd, env=env, stderr=log)
        try:
            deadline = time.monotonic() + 45
            while not os.path.ismount(mnt) and proc.poll() is None and time.monotonic() < deadline:
                time.sleep(0.01)
            if not os.path.ismount(mnt):
                raise RuntimeError("kernel mount failed")
            mounted = elapsed(start)
            read_first(mnt)
            first = elapsed(start)
            result = check(mnt)
            full = elapsed(start)
            subprocess.run(["fusermount3", "-u", mnt], check=True, timeout=10)
            if proc.wait(timeout=40):
                raise RuntimeError("reader failed on shutdown")
        except BaseException:
            log.seek(0)
            sys.stderr.buffer.write(log.read())
            raise
        finally:
            if os.path.ismount(mnt):
                subprocess.run(["fusermount3", "-uz", mnt], check=True, timeout=10)
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
        log.seek(0)
        counters = collections.Counter()
        processes = 0
        for line in log:
            if line.startswith(b"{"):
                counters.update(json.loads(line))
                processes += 1
        if not processes or (mode != "legacy" and processes != 1):
            raise RuntimeError(f"unexpected number of reader reports: {processes}")
        return dict(
            mode=mode,
            mounted_ms=mounted,
            first_file_ms=first,
            full_ms=full,
            readers=processes,
            **result,
            **counters,
        )


def benchmark(args):
    binary = Path(args.binary).resolve(strict=True)
    compiler = os.getenv("CC", "gcc")
    if not shutil.which("fusermount3") or not Path("/dev/fuse").is_char_device():
        raise RuntimeError("requires kernel FUSE")
    if args.s3_scratch and not re.fullmatch(
        r"s3://[a-z0-9][a-z0-9.-]+/[a-zA-Z0-9_-]+(?:/[a-zA-Z0-9_-]+)*", args.s3_scratch
    ):
        raise ValueError("use a dedicated test prefix without a trailing slash")
    runs = []
    report = {
        "system": platform.platform(),
        "cpu": next(
            (
                line.split(":", 1)[1].strip()
                for line in Path("/proc/cpuinfo").read_text().splitlines()
                if line.startswith("model name")
            ),
            "unknown",
        ),
        "compiler": subprocess.check_output([compiler, "--version"], text=True).splitlines()[0],
        "backend": "s3" if args.s3_scratch else "directory",
        "headers": args.headers,
        "trials": args.trials,
        "runs": runs,
        "cache": "new mount per trial, no Drift disk cache, OS cache untouched",
        "timing": "full_ms includes mount, first file and all checks before unmount",
    }
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "mnt").mkdir()
        src = root / "src"
        expected = fixture(src, args.headers)
        target = catalog(src)
        main = (src / "main.c").read_bytes()
        assets = root / "assets"
        assets.mkdir()
        blob = random.Random(SEED).randbytes(3 << 20)
        (assets / "image").write_bytes(blob)
        (assets / "label").write_bytes(b"image\n")

        def first(mnt):
            if (mnt / "main.c").read_bytes() != main:
                raise RuntimeError("incorrect main.c")

        def dense(mnt):
            result = build(mnt, compiler, expected)
            if catalog(mnt) != target:
                raise RuntimeError("incorrect mounted build input")
            return result

        def slice_at(mnt, pos):
            with (mnt / "image").open("rb", buffering=0) as file:
                os.posix_fadvise(file.fileno(), 0, 0, os.POSIX_FADV_RANDOM)
                if os.pread(file.fileno(), 64, pos) != blob[pos : pos + 64]:
                    raise RuntimeError("incorrect asset range")

        def sparse(mnt):
            for offset in ((1 << 20) + 23, len(blob) - 96):
                slice_at(mnt, offset)
            return {"sampled_bytes": 192}

        for name, source, read_first, check in [
            ("dense", src, first, dense),
            ("sparse", assets, lambda mnt: slice_at(mnt, 11), sparse),
        ]:
            store = str(root / name)
            if args.s3_scratch:
                store = f"{args.s3_scratch}/run-{uuid.uuid4().hex}"
                print(f"Retaining generated {name} objects in {store}", file=sys.stderr)
            env = dict(
                os.environ, DRIFT_STORE=store, DRIFT_S3_BRIDGE=str(HERE / "store/s3_bridge.py")
            )
            env.pop("DRIFT_CACHE", None)
            subprocess.run(
                [binary, "push", source], check=True, env=env, stdout=subprocess.DEVNULL, timeout=90
            )
            for index in range(args.trials):
                order = list(MODES)
                rotation = index % len(order)
                order = order[rotation:] + order[:rotation]
                for mode in order:
                    row = trial(root, binary, env, mode, check, read_first)
                    runs.append(dict(workload=name, trial=index + 1, **row))
                    print(
                        name,
                        index + 1,
                        mode,
                        row["full_ms"],
                        "ms",
                        row["gets"],
                        "GETs",
                        file=sys.stderr,
                        flush=True,
                    )
    report["median"] = {}
    for name in ("dense", "sparse"):
        report["median"][name] = {}
        for mode in MODES:
            group = [row for row in runs if row["workload"] == name and row["mode"] == mode]
            keys = ["full_ms", "first_file_ms", "gets", "get_bytes", "readers"]
            if name == "dense":
                keys.append("compile_ms")
            report["median"][name][mode] = {
                k: round(statistics.median(row[k] for row in group), 3) for k in keys
            }
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary")
    parser.add_argument("--trials", type=int, default=3)
    parser.add_argument("--headers", type=int, default=128)
    parser.add_argument(
        "--s3-scratch", help="writes two unique children under a trusted test prefix"
    )
    options = parser.parse_args()
    if not 1 <= options.trials <= 12 or not 1 <= options.headers <= 2048:
        parser.error("use 1..12 trials and 1..2048 headers")
    print(json.dumps(benchmark(options), indent=2))
