"""Time native durable patch publication on disposable incompressible data.

Run python3 -IB tests/patch_spread.py --before ./baseline --after ./drift.
"""
import argparse
import json
import os
import random
import resource
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
import zlib
from bisect import bisect_right
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from reference.driftfs.layout import FRAME
from reference.driftfs.repo import Repo
from test_patch_native import manifest

BLOCK = 4096
SIZE = 64 << 20
ENV = {k: v for k, v in os.environ.items() if not k.startswith("DRIFT_")}


def cli(binary, store, *args):
    run = subprocess.run([binary, "--store", store, "--stats", *args],
                         env=ENV, capture_output=True, timeout=120)
    if run.returncode:
        raise RuntimeError(run.stderr)
    return run


def cases(entry, source):
    """Select actual v1 frames. A Gear boundary need not be block-aligned."""
    rng = random.Random(430)
    frames, groups = [], []
    start = 0
    for _, n, *_ in entry["chunks"]:
        groups.append(range(start, start + n - FRAME + 1, FRAME))
        frames.extend(groups[-1])
        start += n
    assert start == SIZE
    selected = sorted(rng.sample(frames, 128))
    offsets = []
    for pos in selected:
        first = (pos + BLOCK - 1) // BLOCK
        offsets.append(rng.randint(first, (pos + FRAME - BLOCK) // BLOCK) * BLOCK)
    data = [rng.randbytes(BLOCK) for _ in offsets]
    spread = list(zip(offsets, data))
    # Keep touched parent chunks and verified byte count fixed while
    # varying range count. Then keep ranges fixed and vary bytes.
    runs = [g[:sum(pos in g for pos in selected)] for g in groups]
    clustered = list(zip([p + BLOCK for g in runs for p in g], data))
    short = [g[0] + BLOCK for g in runs if g]
    grid = sorted(rng.sample(range(SIZE // FRAME), len(data)))
    return frames, {
        "spread": spread,
        "sequential": [(0, b"".join(data))],
        "grid": [(i * FRAME + rng.randrange(FRAME // BLOCK) * BLOCK, d)
                 for i, d in zip(grid, data)],
        "clustered": clustered,
        "noop": [(at, source[at:at+BLOCK]) for at in offsets],
        "noop_clustered": [(at, source[at:at+BLOCK]) for at, _ in clustered],
        "noop_short": [(at, source[at:at+BLOCK]) for at in short],
    }


def usage():
    r = resource.getrusage(resource.RUSAGE_CHILDREN)
    return r.ru_utime + r.ru_stime


def objects(store):
    return {p.relative_to(store): (p.stat().st_size, p.stat().st_blocks * 512)
            for kind in ("packs", "pages", "commits") for p in (store / kind).glob("*/*")}


def measure(binary, root, seed, base, spec, expected, original, offset, frame):
    store = root / "store"
    # Only immutable objects are linked. Each trial gets a new branch ref,
    # lock and empty output namespace apart from the same pinned objects.
    shutil.copytree(seed, store, copy_function=lambda src, dst:
                    shutil.copyfile(src, dst) if Path(src).parent.name == "refs"
                    else os.link(src, dst))
    initial = objects(store)
    cpu = usage()
    start = time.perf_counter_ns()
    run = cli(binary, store, "patch", "--base", base, "-b", "main", "-m", "edit",
              "--", "asset", spec)
    elapsed = (time.perf_counter_ns() - start) / 1e6
    cpu_ms = (usage() - cpu) * 1000
    stats = json.loads(run.stderr)
    result = json.loads(run.stdout)
    pin = result.pop("commit")
    repo = Repo(store)
    view = repo.snapshot()
    assert view.id == pin and view.commit["parents"] == [base]
    final = objects(store)
    added = [final[p] for p in final.keys() - initial.keys()]
    growth = sum(n for n, _ in added)
    assert stats["cache_hits"] == 0 and stats["put_bytes"] == growth + 64
    assert stats["gets"] == result["patch_pack_gets"] + 3
    assert stats["puts"] == result["patch_pack_puts"] + 3
    assert result["patch_write_bytes"] == sum(
        final[p][0] for p in final.keys() - initial.keys() if p.parts[0] == "packs")
    page, = (repo.origin("pages", h) for h in view.ids)
    result.update(ms=elapsed, cpu_ms=cpu_ms, growth=growth,
                  allocated=sum(n for _, n in added), get_bytes=stats["get_bytes"],
                  put_bytes=stats["put_bytes"], locators=len(view.entry("asset")["chunks"]),
                  raw_page=len(zlib.decompress(page)), page=len(page))
    # Check durable results from fresh sessions outside the publication timer.
    out = root / "restore"
    read = cli(binary, store, "checkout", pin, out)
    assert (out / "asset").read_bytes() == expected
    result["checkout_bytes"] = json.loads(read.stderr)["get_bytes"]
    assert Repo(store).snapshot(base).read("asset") == original
    metadata = json.loads(cli(binary, store, "stat", pin, "asset").stderr)
    for name, at, length in (("block", offset, BLOCK), ("frame", frame, FRAME)):
        probe = cli(binary, store, "cat", pin, "asset", "--offset", str(at),
                    "--length", str(length))
        assert probe.stdout == expected[at:at+length]
        result[name + "_bytes"] = json.loads(probe.stderr)["get_bytes"] - metadata["get_bytes"]
        result[name + "_gets"] = json.loads(probe.stderr)["gets"] - metadata["gets"]
    return result


def benchmark(root, args):
    source = random.Random(137).randbytes(SIZE)
    tree, seed = root / "tree", root / "seed"
    tree.mkdir()
    (tree / "asset").write_bytes(source)
    cli(args.before, seed, "push", tree)
    view = Repo(seed).snapshot()
    frames, profiles = cases(view.entry("asset"), source)
    versions = [("before", args.before)]
    if args.after:
        versions.append(("after", args.after))
    for case in args.cases or profiles:
        parts = profiles[case]
        first = parts[0][0]
        frame = frames[bisect_right(frames, first) - 1]
        expected = bytearray(source)
        for at, data in parts:
            expected[at:at+len(data)] = data
        spec = root / "manifest"
        spec.write_bytes(manifest(SIZE, SIZE, parts))
        samples = {v: [] for v, _ in versions}
        for trial in range(args.repeats):
            for version, binary in versions[::(-1 if trial % 2 else 1)]:
                with tempfile.TemporaryDirectory(dir=root) as work:
                    samples[version].append(measure(
                        binary, Path(work), seed, view.id, spec, expected, source, first, frame))
        for version, rows in samples.items():
            medians = {k: round(statistics.median(r[k] for r in rows), 3) for k in rows[0]}
            print(json.dumps(dict(case=case, version=version, parts=len(parts),
                                  patch_bytes=sum(len(d) for _, d in parts),
                                  median=medians, ms=[round(r["ms"], 3) for r in rows])),
                  flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--before", required=True, type=Path)
    parser.add_argument("--after", type=Path)
    parser.add_argument("--repeats", type=int, default=7)
    parser.add_argument("--cases", nargs="+")
    args = parser.parse_args()
    if not __debug__ or args.repeats < 1:
        parser.error("enable assertions and supply positive --repeats")
    args.before = args.before.resolve(strict=True)
    if args.after:
        args.after = args.after.resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="astra-spread-") as tmp:
        benchmark(Path(tmp), args)
