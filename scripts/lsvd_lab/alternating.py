"""Interleave three Astra revisions and LSVD with one application request in flight.

On a disposable Linux guest, use the sources and library from two completed
Boat lab comparisons. Pass the older baseline as --prior and the two latest
revisions as --base and --candidate. The second comparison may target a
different parent. --lsvd selects the second comparison's liblsvd.so.
Use alternating_report.py to bind the raw trace to the validated results.
"""

import argparse
import contextlib
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter_ns as clock

import barriers
import driver
import guest
from workload import SEED, SIZE, digest, initial

LABELS = ("prior", "baseline", "candidate", "lsvd")


def orders():
    # One Williams square per four addresses. Each engine occupies each position
    # once, with every directed pair of adjacent engines occurring exactly once.
    rng = random.Random(SEED)
    for _ in range(2 * barriers.COUNT // 4):
        labels = list(LABELS)
        starts = list(range(4))
        rng.shuffle(labels)
        rng.shuffle(starts)
        for first in starts:
            yield [labels[(first + shift) % 4] for shift in (0, 1, 3, 2)]


def exercise(handles, homes):
    expected = bytearray(initial())
    rows = []
    guest.syncfs(homes["lsvd"] / "objects")
    origin = clock()
    for index, ((workload, offset, body), order) in enumerate(zip(barriers.trace(), orders(), strict=True)):
        if index % 4 == 0:
            print("cycle", index // 4 + 1, workload, flush=True)
        expected[offset:offset + len(body)] = body
        for slot, label in enumerate(order):
            fd = handles[label]
            objects = homes[label] / "objects"
            before = guest.stored(objects)
            start = clock()
            written = os.pwrite(fd, body, offset)
            accepted = clock()
            if written != len(body):
                raise ValueError("short write")
            os.fsync(fd)
            flushed = clock()
            guest.syncfs(objects)
            finished = clock()
            rows.append(dict(
                engine=label, index=index, slot=slot, workload=workload,
                offset=offset, bytes=written, start_ns=start - origin,
                ack_ns=accepted - start, flush_ns=flushed - accepted,
                syncfs_ns=finished - flushed, total_ns=finished - start,
                store_growth_bytes=guest.stored(objects) - before,
            ))
            if os.pread(fd, written, offset) != body:
                raise ValueError("freshly published bytes differ")
    return rows, digest(expected)


def run(scratch, options):
    sources = {
        "prior": options.prior, "baseline": options.base,
        "candidate": options.candidate, "lsvd": options.base,
    }
    lib = options.lsvd
    homes = {label: scratch / label for label in LABELS}

    def command(label, action, home):
        args = [sys.executable, driver.__file__, action, sources[label], home]
        return [*args, "--lsvd", lib] if label == "lsvd" else args

    result = {
        "started_utc": datetime.now(timezone.utc).isoformat(), "system": guest.system(),
        "probe_sha256": digest(Path(__file__).read_bytes()),
        "binary_sha256": {
            label: digest((lib if label == "lsvd" else source / "drift").read_bytes())
            for label, source in sources.items()
        },
    }
    for label, home in homes.items():
        seed = home / "seed"
        seed.mkdir(mode=0o700, parents=True)
        subprocess.run(command(label, "seed", seed), check=True, timeout=120)
        shutil.copytree(seed / "objects", home / "objects")
    with contextlib.ExitStack() as mounts:
        handles = {}
        for label, home in homes.items():
            path = mounts.enter_context(guest.mounted(command(label, "serve", home), home / "mount"))
            stream = mounts.enter_context(path.open("r+b", buffering=0))
            handles[label] = stream.fileno()
            if os.fstat(stream.fileno()).st_size != SIZE:
                raise ValueError("wrong image size")
        rows, expected = exercise(handles, homes)
        # Capture all four stores before closing any client. No journals or caches.
        for home in homes.values():
            shutil.copytree(home / "objects", home / "cold/objects")
    checks = {}
    for label, home in homes.items():
        if label != "lsvd":
            counters = json.loads((home / "received.json").read_bytes())
            for row, counter in zip((r for r in rows if r["engine"] == label), counters, strict=True):
                row.update(counter)
        print("verify", label, flush=True)
        subprocess.run(command(label, "verify", home / "cold"), check=True, timeout=120)
        checks[label] = (home / "cold/sha256").read_text()
        if checks[label] != expected:
            raise ValueError("fresh process read differs")
    result.update(rows=rows, sha256=checks)
    return result


if __name__ == "__main__":
    os.umask(0o077)
    cli = argparse.ArgumentParser(description=__doc__)
    for name in ("prior", "base", "candidate", "lsvd"):
        cli.add_argument("--" + name, type=lambda p: Path(p).resolve(strict=True), required=True)
    cli.add_argument("--output", type=Path, required=True)
    args = cli.parse_args()
    with tempfile.TemporaryDirectory(dir="/tmp") as directory:
        args.output.write_text(json.dumps(run(Path(directory), args), indent=2) + "\n")
