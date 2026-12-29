"""Compare real layer registration on synthetic roots without mounting anything."""

import argparse
import hashlib
import importlib.util
import itertools
import json
import math
import os
import platform
import random
import tempfile
from pathlib import Path
from statistics import median
from time import perf_counter_ns as clock

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
BASELINE = "ed694db1737c8ab44c381c2094034b47bf45ef2d"
ORIGINAL = {
    "layer_client": "82a513722b7dffa55bbb0dcb6978f81ac091c8fb56efc7857882d3a58a42a65b",
    "layer_mount": "357f5ca240f349264837aae734bc9e9656027a1d08bbd25dfb76675d7e49d5b0",
}
COUNTS = (1, 32, 1000, 4096)
ARMS = ("original", "scalar", "pipeline")
WIDTHS = (4096, 16384)
COLUMNS = ("start_ns", "scan_ns", "ready_ns", "write_ns", "durable_ns")
VOLUME = 32768


def require(check, what):
    if not check:
        raise ValueError(what)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def fingerprints(folder):
    return {name: digest((folder / (name + ".py")).read_bytes()) for name in ORIGINAL}


def load(folder, name):
    spec = importlib.util.spec_from_file_location(name, folder / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def schedule(count):
    rng = random.Random(13091 + count)
    for width in WIDTHS + tuple(reversed(WIDTHS)):
        orders = list(itertools.permutations(ARMS))
        rng.shuffle(orders)
        for seq in orders:
            yield seq, rng.randrange(VOLUME - width + 1), rng.randbytes(width)


def measure(binary, home, arm, api, observer, sizes, offset, payload, expected, epoch):
    adapter, client = api
    begin = clock()
    files = adapter.register(home)
    scanned = clock()
    with client.Layer(binary, home) as layer:
        kw = {"pipeline_stat": True} if arm == "pipeline" else {}
        ops = adapter.Operations(layer, files, **kw)
        ready = clock()
        require(ops.sizes == sizes, "incorrect file sizes")
        require(ops.times == {i: st.st_mtime_ns for i, st in files.items()}, "incorrect modification time")
        require(ops.names == {"/volume" if i == 1 else f"/file-{i}": i for i in sizes}, "incorrect names")
        handle = ops.open("/volume", os.O_RDWR)
        start = clock()
        n = ops.write(None, payload, offset, handle)
        accepted = clock()
        status = ops.fsync(None, 0, handle)
        synced = clock()
        require(n == len(payload) and status == 0, "write or sync failed")
        require(ops.read(None, VOLUME, 0, handle) == expected, "writer read failed")
        with observer.Layer(binary, home, readonly=True) as reader:
            image = reader.read(1, 0, VOLUME)
            require(image == expected, "fresh observer read failed")
        ops.release(None, handle)
    return [begin - epoch, scanned - begin, ready - begin, accepted - start, synced - start, digest(image)]


def collect(binary, prior):
    require(fingerprints(prior) == ORIGINAL, "expected scripts from " + BASELINE)
    old, new = [(load(p, "layer_mount"), load(p, "layer_client")) for p in (prior, SCRIPTS)]
    versions = dict(original=old, scalar=new, pipeline=new)
    rows = []
    epoch = clock()
    for count in COUNTS:
        with tempfile.TemporaryDirectory(prefix="layer-stat-") as temp:
            homes = {arm: Path(temp) / arm for arm in ARMS}
            sizes = {i: VOLUME if i == 1 else (i * 113) % 4093 for i in range(1, count + 1)}
            for home in homes.values():
                base = home / "base"
                base.mkdir(parents=True)
                for ident, n in sizes.items():
                    with (base / str(ident)).open("xb") as output:
                        output.truncate(n)
                with old[1].Layer(binary, home) as seed:
                    require(seed.size(1) == VOLUME, "bad fixture")
            image = bytearray(VOLUME)
            length = 40
            for order, offset, payload in schedule(count):
                image[offset : offset + len(payload)] = payload
                length += 144 + len(payload)
                for arm in order:
                    home = homes[arm]
                    row = measure(binary, home, arm, versions[arm], old[1], sizes, offset, payload, image, epoch)
                    require((home / "layer.wal").stat().st_size == length, "unexpected WAL growth")
                    rows.append([count, len(payload), arm, *row])
    return dict(
        original=BASELINE,
        candidate=fingerprints(SCRIPTS),
        binary=digest(binary.read_bytes()),
        system=[platform.system(), platform.release(), platform.machine(), platform.python_version()],
        window=new[1].STAT_WINDOW,
        columns=["files", "bytes", "arm", *COLUMNS, "observer_sha256"],
        rows=rows,
    )


def save(data, path):
    header = {k: v for k, v in data.items() if k != "rows"}
    with path.open("x") as out:
        out.write(json.dumps(header, indent=2)[:-2] + ',\n  "rows": [\n')
        out.write(",\n".join("    " + json.dumps(row) for row in data["rows"]))
        out.write("\n  ]\n}\n")


def report(data):
    require(data["original"] == BASELINE and data["candidate"] == fingerprints(SCRIPTS), "wrong scripts")
    require(data["columns"] == ["files", "bytes", "arm", *COLUMNS, "observer_sha256"], "wrong fields")
    rows = iter(data["rows"])
    end = 0
    for count in COUNTS:
        times = {k: [] for k in ARMS}
        image = bytearray(VOLUME)
        for order, offset, payload in schedule(count):
            image[offset : offset + len(payload)] = payload
            for key in order:
                files, width, arm, start, scan, ready, write, durable, sha = next(rows)
                require((files, width, arm) == (count, len(payload), key), "unbalanced order")
                require(start >= end and 0 < scan < ready and 0 < write < durable, "invalid clock")
                end = start + ready + durable
                require(digest(image) == sha, "stale observer")
                times[arm].append((scan, ready, write, durable))
        print(f"files={count}, median scan/ready/write/durable and p95 ready in ms")
        for arm in ARMS:
            cohort = times[arm]
            values = [median(series) for series in zip(*cohort, strict=True)]
            values.append(sorted(r[1] for r in cohort)[math.ceil(0.95 * len(cohort)) - 1])
            print(arm, *(round(v / 1e6, 4) for v in values))
        for label in ("original", "scalar"):
            pairs = list(zip(times["pipeline"], times[label], strict=True))
            diffs = [a[1] - b[1] for a, b in pairs]
            print("pipeline minus", label, "paired median ready ms", round(median(diffs) / 1e6, 4),
                  "lower", sum(v < 0 for v in diffs), "/", len(diffs))
    require(next(rows, None) is None, "extra observations")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin", type=Path)
    parser.add_argument("--prior-scripts", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--verify", type=Path)
    args = parser.parse_args()
    if args.verify:
        report(json.loads(args.verify.read_bytes()))
    else:
        if not (args.bin and args.prior_scripts and args.output):
            parser.error("supply --bin, --prior-scripts and --output")
        result = collect(args.bin.resolve(strict=True), args.prior_scripts.resolve(strict=True))
        report(result)
        save(result, args.output)
