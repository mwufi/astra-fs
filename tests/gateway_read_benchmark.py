"""Pair full-page and adaptive reads against fresh loopback Blood gateways."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import math
import os
import statistics
import subprocess
import sys
import tempfile
import threading
from collections import Counter
from functools import wraps
from pathlib import Path
from time import perf_counter_ns as clock
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT)]

import astra_auth
import astra_gateway
import astra_mount

from bridges.cloud import http
from reference.driftfs.layout import Packer
from reference.driftfs.repo import Repo
from scripts.lsvd_lab.workload import COUNT, PAGE, SEED, initial, offsets

CHUNK = 2 << 20
TAIL = 2 << 30
BIN = Path(os.environ.get("DRIFT_BIN", ROOT / "drift")).resolve()


def fixtures(root, large):
    data = initial()
    source = root / "input"
    source.mkdir()
    (source / "volume").write_bytes(data)
    subprocess.run(
        [BIN, "--store", root / "objects", "push", source],
        check=True,
        stdout=subprocess.DEVNULL,
        timeout=60,
    )
    points = offsets(SEED, 0, 4096)
    cases = {
        "random_4k": (4096, points),
        "random_16k": (16384, offsets(SEED, 1, 16384)),
        "pointers": (8, offsets(SEED, 0, 8)),
        "clustered": (4096, [p // PAGE * PAGE + i * 4096 for p in points[:32] for i in range(4)]),
        "short_scan": (4096, range(0, COUNT * 4096, 4096)),
        "late_scan": (4096, range(12 * PAGE, 12 * PAGE + COUNT * 4096, 4096)),
        "sequential_4k": (4096, range(0, COUNT * PAGE, 4096)),
        "sequential_128k": (PAGE, range(0, COUNT * PAGE, PAGE)),
    }
    for name, (width, starts) in cases.items():
        yield "main", name, [(p, data[p : p + width]) for p in starts]

    # Deliberately use complete 2 MiB locators so every requested block
    # falls within one frame. Optional 2 GiB prefix uses unique real data.
    repo = Repo(root / "objects")
    packer = Packer({}, repo.io.put)
    locators = []
    prefix = TAIL if large else 0
    for index in range(prefix // CHUNK):
        payload = hashlib.shake_256(f"prefix/{index}".encode()).digest(CHUNK)
        locators.append(packer.add(payload))
    for start in range(0, COUNT * PAGE, CHUNK):
        locators.append(packer.add(data[start : start + CHUNK]))
    packer.flush()
    entries = {
        "": {"kind": "dir", "mode": 0o700, "mtime": 0},
        "volume": {
            "kind": "file",
            "mode": 0o600,
            "mtime": 0,
            "size": prefix + COUNT * PAGE,
            "chunks": locators,
        },
    }
    repo._finish("fixed", None, None, entries, "fixed 2 MiB locators")
    yield "fixed", "aligned_2m", [(prefix + p, data[p : p + 4096]) for p in points]


def configure(root):
    auth = ["--auth-file", str(root / "users.json"), "--output-dir", str(root / "keys")]
    with contextlib.redirect_stdout(io.StringIO()):
        if astra_auth.main(["init", *auth]) or astra_auth.main(["add", "--name", "reader", *auth]):
            raise RuntimeError("fixture credentials failed")
    return astra_gateway.options(
        [
            "--bin",
            str(BIN),
            "--port",
            "0",
            "--store",
            str(root / "objects"),
            "--state",
            str(root / "state"),
            "--auth-file",
            str(root / "users.json"),
        ]
    )


def observe(stack, fields, owner, name, label):
    method = getattr(owner, name)

    @wraps(method)
    def observed(*args, **kwargs):
        start = clock()
        result = method(*args, **kwargs)
        fields[label + "_ns"] += clock() - start
        fields[label + "_calls"] += 1
        if isinstance(result, bytes):
            fields[label + "_bytes"] += len(result)
        return result

    stack.enter_context(patch.object(owner, name, observed))


def replay(server, root, branch, requests, small, profile):
    url = f"http://127.0.0.1:{server.server_port}"
    with contextlib.ExitStack() as stack:
        api = stack.enter_context(
            contextlib.closing(astra_mount.astra.Gateway(url, root / "keys/reader.token"))
        )
        fs = stack.enter_context(
            contextlib.closing(astra_mount.FileSystem(api, branch, root / "cache"))
        )
        if fs.pages.small_ranges is not True:
            raise ValueError("gateway did not advertise small ranges")
        fs.pages.small_ranges = small
        ops = astra_mount.Operations(fs)
        handle = ops.open("/volume", os.O_RDONLY)
        stack.callback(ops.release, None, handle)
        if not requests:
            return {}
        detail = Counter()
        if profile:
            view = stack.enter_context(server.origin.view(fs.pin))
            observe(stack, detail, api, "request", "http")
            observe(stack, detail, http, "authenticate", "auth")
            observe(stack, detail, view, "read", "snapshot")
            observe(stack, detail, view.reader, "read", "native_pipe")

        result = {}
        for phase in ("cold", "repeat"):
            detail.clear()
            before = server.meter.copy()
            times = []
            for pos, expected in requests:
                start = clock()
                actual = ops.read(None, len(expected), pos, handle)
                times.append(clock() - start)
                if actual != expected:
                    raise ValueError("byte mismatch")
            meter = server.meter - before
            if phase == "repeat" and meter["ranges"]:
                raise ValueError("unexpected repeat fetch")
            result[phase] = {
                "operations": len(times),
                "mean_ns": sum(times) // len(times),
                "p50_ns": int(statistics.median(times)),
                "p95_ns": sorted(times)[math.ceil(len(times) * 0.95) - 1],
                "http_bytes": meter["file_bytes"],
                "ranges": meter["ranges"],
                **detail,
            }
        if fs.pages.received != result["cold"]["http_bytes"]:
            raise ValueError("inconsistent byte counters")
        return result


def trial(opts, root, branch, requests=(), *, small=False, profile=False):
    with tempfile.TemporaryFile() as counters:
        with astra_gateway.serve(opts) as server:
            server.origin.stats = True
            server.origin.engine.reader_stderr = counters
            thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
            thread.start()
            try:
                result = replay(server, root, branch, requests, small, profile)
            finally:
                server.shutdown()
                thread.join()
        counters.seek(0)
        storage = json.load(counters)
    if storage["puts"] or storage["cache_hits"]:
        raise ValueError("expected a cold, read-only directory store")
    result["origin"] = {k: storage[k] for k in ("gets", "get_bytes")}
    return result


def measure(root, rounds, large, profile):
    opts = configure(root)
    result = {}
    for branch, name, requests in fixtures(root, large):
        meta = trial(opts, root, branch)["origin"]
        variants = {"page": [], "adaptive": []}
        for turn in range(rounds):
            for variant in reversed(variants) if turn % 2 else variants:
                row = trial(
                    opts, root, branch, requests, small=variant == "adaptive", profile=profile
                )
                for key in meta:
                    row["origin"][key] -= meta[key]
                variants[variant].append(row)
        result[name] = variants
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", type=int, default=4)
    parser.add_argument("--large", action="store_true", help="write an extra 2 GiB of unique data")
    parser.add_argument("--profile", action="store_true", help="also record nested call timings")
    args = parser.parse_args()
    if not 1 <= args.rounds <= 20:
        parser.error("choose 1 to 20 rounds")
    os.umask(0o077)
    with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, clear=True):
        root = Path(folder).resolve()
        os.environ.update(HOME=str(root), TMPDIR=str(root), PATH=os.defpath)
        print(json.dumps(measure(root, args.rounds, args.large, args.profile), indent=2))
