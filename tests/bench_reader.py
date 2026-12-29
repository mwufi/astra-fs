"""Compare pinned Blood readers on identical local v1 objects, without FUSE."""

import argparse
import hashlib
import json
import os
import random
import statistics
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from bridges.cloud.origin import Patch
from bridges.mount import Engine, Snapshot, _Stream
from reference.driftfs.layout import FRAME, Packer
from reference.driftfs.repo import Repo


def fixture(root):
    """Publish a real patch and an equivalent v1 layout with individual frame locators."""
    repo = Repo(root / "store")
    empty = root / "empty"
    empty.mkdir()
    start = repo.push("main", empty)
    packer = Packer({}, repo.io.put)
    prefix = b"header!" * 31
    data = hashlib.shake_256(b"reader").digest(128 * FRAME - 259)
    head, body = packer.add(prefix), packer.add(data)
    packer.flush()
    asset = dict(kind="file", mode=0o644, mtime=0, size=len(prefix) + len(data), chunks=[head, body])
    rows = dict(start.entries, original=asset)
    base = repo.publish("main", start.id, rows, {})
    at = len(prefix) + 13 * FRAME - 3
    edit = b"changed!"
    spec = Patch("main", base.id, "original", asset["size"], "edit", asset["size"], ((at, edit),))
    rows["patched"], _ = spec.rewrite(repo, asset)
    before = prefix + data
    after = before[:at] + edit + before[at + len(edit) :]

    # Reuse untouched frame hashes, offsets and pack IDs from the original locator.
    parts = []
    for j, digest in enumerate(body[5]):
        offset = j * FRAME
        block = after[len(prefix) + offset : len(prefix) + offset + FRAME]
        if j in (12, 13):
            parts.append(packer.add(block))
        else:
            parts.append([digest, len(block), body[2], body[3] + offset, body[4], []])
    packer.flush()
    rows["split"] = dict(asset, chunks=[head, *parts])
    # A long, irregular locator list without storing a second copy of the data.
    rows["long"] = dict(asset, size=128 * len(after), chunks=rows["split"]["chunks"] * 128)
    pin = repo.publish("main", base.id, rows, {}).id
    return pin, {"original": before, "patched": after, "split": after, "long": after}, len(prefix)


def workloads(values, start):
    rng = random.Random(312)
    names = ("original", "patched", "split")
    size = len(values["patched"])
    yield "repeat", [("patched", start + 13 * FRAME + 19, 4096)] * 512
    yield "aliases", [(names[i % 3], start + (i % 16) * FRAME + 7, 4096) for i in range(384)]
    yield "random", [
        (rng.choice(names), rng.randrange(size - 4096), 4096) for _ in range(512)
    ]
    yield "scan", [("patched", start + i * FRAME, 8 * FRAME) for i in range(0, 120, 8)]
    yield "split", [("split", start + i * FRAME, 8 * FRAME) for i in range(0, 120, 8)]
    yield "far", [
        ("long", rng.randrange(64, 128) * size + start + rng.randrange(16) * FRAME, 4096)
        for _ in range(512)
    ]


def measure(binary, store, pin, requests, adapter=False):
    engine = Engine(binary, store)
    with tempfile.TemporaryFile() as log:
        engine.reader_stderr = log
        # _Stream uses the real DRIFT/1 protocol with no Python frame cache.
        view = Snapshot(engine, pin, stats=True) if adapter else _Stream(engine, pin, False, True, 30)
        try:
            start = time.perf_counter_ns()
            for path, offset, expected in requests:
                if view.read(path, offset, len(expected)) != expected:
                    raise AssertionError((path, offset, len(expected)))
            elapsed = time.perf_counter_ns() - start
        finally:
            view.close()
        log.seek(0)
        stats = json.loads(log.read().splitlines()[-1])
    return stats["gets"], stats["get_bytes"], elapsed / 1e6


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", nargs="+", type=Path)
    parser.add_argument("--rounds", type=int, default=3)
    args = parser.parse_args()
    if args.rounds < 1:
        parser.error("expected a positive number of rounds")
    with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ):
        os.environ.pop("DRIFT_CACHE", None)
        root = Path(directory)
        pin, values, start = fixture(root)
        store = root / "store"
        idle = {b: measure(b, store, pin, []) for b in args.binary}
        for name, spans in workloads(values, start):
            requests = []
            for path, offset, length in spans:
                pos = offset % len(values[path])
                expected = values[path][pos : pos + length]
                if len(expected) != length:
                    raise AssertionError("fixture request crosses a repetition")
                requests.append((path, offset, expected))
            for adapter in ([False, True] if name in ("repeat", "aliases", "scan") else [False]):
                samples = {b: [] for b in args.binary}
                for i in range(args.rounds):
                    for b in args.binary[:: 1 if i % 2 == 0 else -1]:
                        samples[b].append(measure(b, store, pin, requests, adapter))
                for b, runs in samples.items():
                    (gets, size), = {(g - idle[b][0], n - idle[b][1]) for g, n, _ in runs}
                    print(json.dumps(dict(
                        binary=b.name, workload=name, adapter=adapter, requests=len(spans),
                        returned=sum(n for _, _, n in spans), gets=gets, get_bytes=size,
                        median_ms=round(statistics.median(t for _, _, t in runs), 3),
                    )), flush=True)


if __name__ == "__main__":
    main()
