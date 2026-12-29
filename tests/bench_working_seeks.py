#!/usr/bin/env python3
"""Compare sparse Mac drive seeks and ordinary reads in a paused working folder.

DRIFT_BIN=/path/to/drift python3 -IB tests/bench_working_seeks.py
Only synthetic loopback traffic. No mount, full upload, or full download.
"""

import argparse
import contextlib
import hashlib
import io
import json
import math
import os
import platform
import random
import statistics
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / d) for d in ("tests", "scripts", "mac/Drive", "mac/Local")]
from bench_scrub import Synthetic, gateway, require
from bridges.cloud.origin import Native
from filesystem import FileSystem
import offline
from reference.driftfs.layout import FRAME, Packer
from reference.driftfs.repo import Repo
from scripts import astra, astra_auth

MIB = 1 << 20
NAME = "original.mov"
TILE = 4 * FRAME + 37  # stagger the native verification frames against drive pages
BOUNDARY = 2 << 30
SIZE = (BOUNDARY // TILE + 4) * TILE
WIDTHS = (4096, 65536)


def allocated(root):
    count = sum(p.stat().st_blocks * 512 for p in root.rglob("*") if p.is_file())
    require(count <= 64 * MIB, "scratch allocation budget exceeded")
    return count


def fixture(store, seed):
    rng = random.Random(seed)
    # Separate tiles for every seek. Include one crossing 2 GiB and one at EOF.
    offsets = [i * TILE + rng.randrange(FRAME, TILE - FRAME - max(WIDTHS))
               for i in rng.sample(range(1, BOUNDARY // TILE - 1), 30)]
    offsets.extend([BOUNDARY - 2048, SIZE - max(WIDTHS)])
    rng.shuffle(offsets)
    tiles = {p // TILE: hashlib.shake_256(f"{seed}/{p}".encode()).digest(TILE) for p in offsets}
    require(len(tiles) == len(offsets), "two seeks share a tile")
    packer = Packer({}, store.put)
    hole = packer.add(bytes(TILE))
    chunks = [hole] * (SIZE // TILE)
    for index, data in tiles.items():
        chunks[index] = packer.add(data)
    packer.flush()
    rows = {"": dict(kind="dir", mode=0o755, mtime=1),
            NAME: dict(kind="file", mode=0o600, size=SIZE, mtime=1, chunks=chunks)}
    pin = Repo(store)._finish("main", None, None, rows, "sparse seek fixture").id
    return pin, tiles, offsets


def traffic(api, store):
    meter = api.json("meter")
    require(not meter["whole_files"] and not meter["upload_bytes"], "unexpected full transfer")
    return dict(gateway_bytes=meter["file_bytes"], ranges=meter["ranges"],
                pack_gets=store.stats["pack_gets"], pack_bytes=store.stats["pack_bytes"])


def deferred(root, api, pin, store):
    stop = threading.Event()
    reports = []

    def report(row):
        reports.append(row)
        if row["phase"] == "ready":
            stop.set()

    config = dict(origin=api.origin, token=api.token, personal=True, branch="main",
                  subtree="", commit=pin, fileLimit=32 * MIB)
    # A broken size gate must fail before it can allocate the full local clip.
    with patch.object(offline.astra.Gateway, "read", side_effect=AssertionError("full download")):
        offline.run(config, root, stop, os.getppid(), report)
    last = reports[-1]
    require(last["phase"] == "ready" and last["skipped"] == 1 and last["commit"] == pin,
            "original was not deferred")
    path = root / ".astra-fs" / "Offline" / last["key"] / offline.NAME / NAME
    require(path.parent.is_dir() and not os.path.lexists(path), "expected no placeholder")
    require(not any(traffic(api, store).values()), "read payload before first seek")
    return path


def populate(path, tiles):
    # Prepare an already-local control with the helper stopped. Never restart
    # sync on this fixture. Refuse filesystems which allocate sparse holes.
    with path.open("xb", buffering=0) as f:
        f.truncate(4 * MIB)
        require(os.fstat(f.fileno()).st_blocks * 512 < MIB, "sparse files required")
        for index, data in sorted(tiles.items()):
            require(os.pwrite(f.fileno(), data, index * TILE) == TILE, "short write")
        os.fsync(f.fileno())
    stat = path.stat()
    require(stat.st_size == SIZE and stat.st_blocks * 512 <= 32 * MIB, "allocation budget")
    return stat.st_blocks * 512


def measure(read, requests, api, store):
    before = traffic(api, store)
    times = []
    for offset, expected in requests:
        start = time.perf_counter_ns()
        data = read(offset, len(expected))
        times.append(time.perf_counter_ns() - start)
        require(data == expected, f"wrong bytes at {offset}")
    delta = {key: n - before[key] for key, n in traffic(api, store).items()}
    return dict(application_bytes=sum(len(data) for _, data in requests), **delta,
                total_ms=round(sum(times) / 1e6, 4),
                median_us=statistics.median(times) / 1000,
                p95_us=sorted(times)[math.ceil(.95 * len(times)) - 1] / 1000)


def trial(root, binary, store, pin, local, requests):
    with gateway(root, store, binary) as api:
        initial = traffic(api, store)
        results = {}
        for name in ("drive_cold", "drive_new_client"):
            client = astra.Gateway.session(api.origin, api.token)
            with contextlib.closing(FileSystem(client, pin, root / name, writable=False)) as fs:
                ino = fs.lookup(1, NAME)
                require(fs.getattr(ino)["size"] == SIZE, "wrong drive size")
                require(traffic(api, store) == initial, "payload read during open")

                def drive(offset, count):
                    return fs.read_with_attrs(ino, offset, count)[0]

                results[name] = measure(drive, requests, api, store)
                if name == "drive_cold":
                    results["drive_replay"] = measure(drive, requests, api, store)
            initial = traffic(api, store)
        with local.open("rb", buffering=0) as f:
            def pread(offset, count):
                return os.pread(f.fileno(), count, offset)

            results["local_first"] = measure(pread, requests, api, store)
            results["local_replay"] = measure(pread, requests, api, store)

        require(results["drive_cold"]["pack_bytes"] > 0, "missing native reads")
        require(0 < results["drive_new_client"]["gateway_bytes"]
                == results["drive_cold"]["gateway_bytes"], "client miss totals changed")
        for name, row in results.items():
            if name != "drive_cold":
                require(row["pack_bytes"] == 0, f"unexpected pack read in {name}")
            if name not in {"drive_cold", "drive_new_client"}:
                require(row["gateway_bytes"] == 0, f"unexpected transfer in {name}")
        return results


def run(root, binary, args):
    with contextlib.redirect_stdout(io.StringIO()):
        require(astra_auth.main(["init", "--auth-file", str(root / "auth.json"),
                                 "--output-dir", str(root / "tokens")]) == 0, "local auth setup")
    store = Synthetic(root / "objects", {}, args.delay_ms)
    pin, tiles, offsets = fixture(store, args.seed)
    with gateway(root, store, binary) as api:
        local = deferred(root, api, pin, store)
        skipped = dict(status="deferred_absent", limit_bytes=32 * MIB, application_bytes=0,
                       latency_ms=None, **traffic(api, store))
    local_bytes = populate(local, tiles)
    scratch = allocated(root)
    rounds = []
    for i in range(args.rounds):
        row = {}
        for width in (WIDTHS if i % 2 == 0 else reversed(WIDTHS)):
            requests = []
            for pos in offsets:
                offset = SIZE - width if pos == SIZE - max(WIDTHS) else pos
                index, start = divmod(offset, TILE)
                data = tiles[index][start:start + width]
                require(len(data) == width, "seek crossed tile")
                requests.append((offset, data))
            row[str(width)] = trial(root, binary, store, pin, local, requests)
        scratch = max(scratch, allocated(root))
        rounds.append(row)
    return dict(size_bytes=SIZE, tile_bytes=TILE, local_allocated_bytes=local_bytes,
                scratch_sample_max_bytes=scratch, seed=args.seed, offsets_64k=offsets,
                pack_written_bytes=store.stats["pack_write_bytes"],
                requests_per_pass=len(offsets), pack_delay_ms=args.delay_ms, mounted=False,
                local_setup="sparse file placed after sync stopped, OS cache uncontrolled",
                working_folder=skipped, rounds=rounds)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=int, default=471)
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--delay-ms", type=int, default=0)
    args = parser.parse_args()
    if args.rounds < 1 or args.delay_ms < 0 or not os.getenv("DRIFT_BIN"):
        parser.error("set DRIFT_BIN, use positive rounds and nonnegative delay")
    binary = Path(os.environ["DRIFT_BIN"]).resolve(strict=True)
    # Enable the same per-path scan policy as the Mac R2 helper.
    with tempfile.TemporaryDirectory() as tmp, patch.object(Native, "stream_reads", True):
        report = run(Path(tmp).resolve(), binary, args)
    report.update(system=platform.system(), release=platform.release(), arch=platform.machine(),
                  python=platform.python_version(),
                  native_sha256=hashlib.sha256(binary.read_bytes()).hexdigest())
    print(json.dumps(report, indent=2))
