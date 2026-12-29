"""Offline, paired comparison. All durations in each trace are elapsed nanoseconds."""

import argparse
import hashlib
import itertools
import json
import math
import random
import sys
from pathlib import Path
from statistics import median

sys.path.insert(0, str(Path(__file__).resolve().parent))
import run_matched
import verify
from probes import require

ROOT = Path(__file__).resolve().parent
WIDTHS = (4096, 16384)
PHASES = ("rbd_flush_ns", "tracking_ns", "object_sync_ns", "directory_sync_ns")


def q(values, p):
    return sorted(values)[math.ceil(len(values) * p) - 1]


def paired(a, b, group):
    """Resample whole balanced groups, retaining every original timing."""
    ds = [x - y for x, y in zip(a, b, strict=True)]
    require(len(ds) % group == 0 and len(ds) > group, "incomplete cycles")
    blocks = [ds[i : i + group] for i in range(0, len(ds), group)]
    rng = random.Random(44092)
    samples = []
    for _ in range(20000):
        vals = []
        for _ in blocks:
            vals.extend(rng.choice(blocks))
        samples.append(median(vals))
    return dict(
        delta_us=median(ds) / 1e3,
        low_us=q(samples, 0.025) / 1e3,
        high_us=q(samples, 0.975) / 1e3,
        lower=sum(x < 0 for x in ds),
        higher=sum(x > 0 for x in ds),
        ties=ds.count(0),
        lower_blocks=sum(median(block) < 0 for block in blocks),
        blocks=len(blocks),
    )


def validated(comparison, first, source):
    sys.path.insert(1, str(source / "scripts/lsvd_lab"))
    import matched
    import layer_veto
    from workload import digest, initial

    require(
        comparison["pins"] == first["pins"] and comparison["archives"] == first["archives"],
        "different inputs",
    )
    require(comparison["checks"] == first["checks"], "different preflight")
    layer_veto.validate(comparison["gates"]["results"])
    require(comparison["gates"] == first["gates"], "wrong gates")
    files = set(run_matched.PROGRAMS) | {"layer_guest.py", "layer_workload.py", "layer_driver.py"}
    require(set(comparison["scripts"]) == files, "wrong program set")
    for name in files:
        path = (ROOT if name in run_matched.PROGRAMS else source / "scripts/lsvd_lab") / name
        require(
            hashlib.sha256(path.read_bytes()).hexdigest() == comparison["scripts"][name],
            "wrong script " + name,
        )
    data = comparison["matched"]
    require(
        data["binaries"]
        == {
            "layer": first["binaries"]["baseline/labs/layer/astra-layer"],
            "lsvd": first["binaries"]["lsvd/liblsvd.so"],
        },
        "wrong binary",
    )
    require(
        data["clock"]["monotonic"]
        and not data["clock"]["adjustable"]
        and data["clock"]["implementation"] == "clock_gettime(CLOCK_MONOTONIC)"
        and data["clock"]["resolution"] == 1e-09,
        "bad clock",
    )
    ops = list(matched.operations())
    count = len(ops)
    require(count == 144 and data["verified_object_sets"] == count, "missing publication receipts")
    require(
        data["initial_lengths"] == {"base/1": 64 << 20, "layer.wal": 40, "layer.init": 40},
        "bad initial file",
    )
    expected = dict(data["initial_lengths"])
    image = bytearray(initial())
    checks = []
    end = 0
    require(data["identities_unchanged"], "file identity changed")
    rows = data["rows"]
    require(
        set(rows) == set(matched.ARMS) and all(len(r) == count for r in rows.values()),
        "partial experiment",
    )
    for start in range(0, count, 6):
        require(
            set(rec[0] for rec in ops[start : start + 6]) == set(itertools.permutations(matched.ARMS)),
            "unbalanced orders",
        )
    for i, (order, offset, block) in enumerate(ops):
        image[offset : offset + len(block)] = block
        expected["layer.wal"] += 144 + len(block)
        if (i + 1) % 72 == 0:
            checks.append(digest(image))
        for slot, key in enumerate(order):
            row = rows[key][i]
            require(
                (row["offset"], row["width"], row["slot"]) == (offset, len(block), slot), "wrong edit"
            )
            require(row["start_ns"] >= end, "overlap")
            require(
                min(row["write_ns"], row["fsync_ns"]) > 0
                and row["write_ns"] + row["fsync_ns"] == row["total_ns"],
                "wrong timer",
            )
            end = row["start_ns"] + row["total_ns"]
            if key == "lsvd_durable":
                receipts = row["durable"]
                require(
                    set(receipts) == set(PHASES)
                    and min(receipts.values()) > 0
                    and sum(receipts.values()) <= row["fsync_ns"],
                    "bad adapter timing",
                )
    require(data["final_lengths"] == expected, "missing WAL record")
    require(data["checks"] == dict.fromkeys(matched.ARMS, checks), "cold image failed")
    for rec, (width, key) in zip(
        comparison["object_trace"], itertools.product(WIDTHS, matched.ARMS), strict=True
    ):
        require((rec["width"], rec["engine"]) == (width, key), "wrong syscall case")
        _, offset, block = next(op for op in ops if len(op[2]) == width)
        image = bytearray(initial())
        image[offset : offset + width] = block
        require(digest(image) == rec["check"], "wrong syscall image")
        paths = {
            "layer": [["object", "pwrite64"]] * 2 + [["object", "fsync"]],
            "lsvd": [["object", "pwritev"]],
            "lsvd_durable": [["object", "pwritev"], ["object", "fsync"], ["directory", "fsync"]],
        }
        require(rec["ops"] == paths[key], "unverified barrier")
        require(
            set(rec["delta"]) == {"writes", "sectors", "flushes"} and min(rec["delta"].values()) >= 0,
            "missing block counters",
        )
    return rows


def analyze(first, comparison, source):
    verify.validate(first, source)
    rows = validated(comparison, first, source)
    print("Measured file clocks and interval endpoints use microseconds.")
    for width in WIDTHS:
        print("Edit bytes", width)
        values = {}
        for name, series in rows.items():
            tests = [r for r in series if r["width"] == width]
            values[name] = [r["total_ns"] for r in tests]
            print(
                name,
                "write, fsync, total, p95, worst",
                *[
                    round(v / 1e3, 3)
                    for v in (
                        median(r["write_ns"] for r in tests),
                        median(r["fsync_ns"] for r in tests),
                        median(values[name]),
                        q(values[name], 0.95),
                        max(values[name]),
                    )
                ],
            )
        for name in ("lsvd", "lsvd_durable"):
            print("Astra minus", name, paired(values["layer"], values[name], 6))
        left, right = ([r for r in rows[key] if r["width"] == width] for key in ("layer", "lsvd_durable"))
        reduced = [
            (x["total_ns"] - y["total_ns"], x["slot"] < y["slot"])
            for x, y in zip(left, right, strict=True)
        ]
        halves = (reduced[:36], reduced[36:])
        print(
            "Astra minus adapter, first/second half and Astra earlier/later within triplet, median us",
            *[round(median(d for d, _ in group) / 1e3, 3) for group in halves],
            *[
                round(median(d for d, earlier in reduced if earlier == flag) / 1e3, 3)
                for flag in (True, False)
            ],
        )
        for item in PHASES:
            print(
                item,
                "median us",
                round(
                    median(r["durable"][item] for r in rows["lsvd_durable"] if r["width"] == width) / 1e3,
                    3,
                ),
            )
        for name in ("layer", "lsvd"):
            inputs = first["study"]["rows"]

            def clocks(label):
                return [r["ack_ns"] + r["flush_ns"] for r in inputs[label] if r["block_bytes"] == width]

            print(name, "probe minus plain", paired(clocks(name + "_probe"), clocks(name), 4))
    print("All readers, orders, barriers, clocks and script digests verified.")


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--source", required=True, type=Path)
    cli.add_argument("--evidence", type=Path, default=ROOT / "evidence.json")
    cli.add_argument("--comparison", type=Path, default=ROOT / "comparison.json")
    args = cli.parse_args()
    analyze(
        json.loads(args.evidence.read_bytes()),
        json.loads(args.comparison.read_bytes()),
        args.source.resolve(strict=True),
    )
