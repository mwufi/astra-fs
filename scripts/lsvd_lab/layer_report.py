"""Recompute the publication, recovery and image checks for the local-layer experiment."""

import argparse
import json
import re
from datetime import datetime
from math import ceil
from pathlib import Path
from statistics import median

import boat
import layer_boat
import layer_veto
import layer_workload as plan
from alternating_report import interval
from report import require
from workload import COUNT, SEED, SIZE, digest, initial, reads

TITLES = {
    "v1_local": "Astra v1 journal",
    "layer": "Astra v2 WAL",
    "lsvd": "LSVD objects",
    "v1_publish": "Astra v1 branch",
}
WIDTHS = (4096, 16384)
WRITE_NAMES = tuple(f"{kind}_{width}" for kind in ("spread", "overwrite") for width in WIDTHS)
READ_NAMES = tuple(name for name, _, _ in reads(SEED))
EDITED = ("edited_4096", "edited_16384")


def provenance(data):
    require(data["image_bytes"] == SIZE, "image size mismatch")
    for key, names, width in (
        ("revisions", ("lsvd", "baseline"), 40),
        ("archive_sha256", ("lsvd", "baseline", "harness"), 64),
        ("program_sha256", layer_boat.PROGRAMS, 64),
        ("binaries", ("v1", "layer", "lsvd"), 64),
    ):
        fields = data[key]
        require(set(fields) == set(names), f"wrong {key} fields")
        require(all(re.fullmatch(f"[a-f0-9]{{{width}}}", v) for v in fields.values()), f"invalid {key}")
    require(data["revisions"]["lsvd"] == boat.LSVD, "wrong LSVD revision")
    checks = data.get("preflight", {})
    older = data["revisions"]["baseline"] == layer_veto.OLD
    require(checks.get("native") == "passed", "missing native checks")
    minimum = dict(zip(layer_boat.SUITES, (13, 5 if older else 13, 8), strict=True))
    if not older:
        minimum.update({"strict": 18, "native-unit": 3})
        require(checks.get("native-eio") == list(layer_boat.FAULTS), "missing injected fault")
    for name, count in minimum.items():
        require(type(checks.get(name)) is int and checks[name] >= count, "incomplete suite " + name)
    for name, expected in data["program_sha256"].items():
        require(boat.sha256(boat.HERE / name) == expected, "guest script differs")
    stamps = [datetime.fromisoformat(data["starts"][name]) for name in layer_boat.PARTS]
    require(stamps[0] < stamps[1] < stamps[2], "experiments out of order")
    if older:
        require("gates" not in data, "the first prototype predates the veto checks")
    else:
        gates = data.get("gates", {})
        require(gates.get("passed") == ["native-unit", "native-eio", "strict"], "missing fault checks")
        layer_veto.validate(gates["results"])
        require(
            re.fullmatch("[a-f0-9]{64}", gates["files"]["control.tar"])
            and re.fullmatch("[a-f0-9]{64}", gates["results"]["control"]["sha256"])
            and gates["results"]["control"]["sha256"] != data["binaries"]["layer"],
            "missing independent control",
        )
        require(
            gates["results"]["current"]["sha256"] == data["binaries"]["layer"],
            "different tested and timed binaries",
        )
        require(
            gates["files"]["lsvd_lab/layer_veto.py"] == boat.sha256(boat.HERE / "layer_veto.py"),
            "veto script differs",
        )


def validate_crashes(rows):
    checks = plan.crash_checks()
    require([(r["engine"], r["mode"]) for r in rows] == list(plan.cases()), "missing crash case")
    for row in rows:
        keys = ["sha256"]
        if row["engine"] == "lsvd":
            keys.append("original_cache_sha256")
        for key in keys:
            require(row.get(key) in checks.values(), "missing or torn recovered image")
            if row["mode"] in plan.BARRIERS:
                require(row[key] == checks["new"], "synchronized image lost after SIGKILL")


def memory(engine, row):
    require(type(row["mount_peak_kib"]) is int and row["mount_peak_kib"] > 0, "invalid mount peak")
    require(("worker_peak_kib" in row) == (engine == "layer"), "missing or unexpected layer helper")
    if engine == "layer":
        require(type(row["worker_peak_kib"]) is int and row["worker_peak_kib"] > 0, "invalid helper peak")


def validate_row(engine, row, previous, width, *, batch=False, write=True):
    require(all(type(value) is int for value in row.values()), "non-integer measurement")
    require(row["start_ns"] >= previous, "overlapping workload")
    require(row["block_bytes"] == width, "wrong block size")
    if batch:
        require(row["operations"] == COUNT, "wrong batch size")
        require(
            0 < row["p50_ns"] <= row["p95_ns"] <= row["p99_ns"] <= row["wall_ns"], "invalid percentiles"
        )
    if not write:
        return row["start_ns"] + row["wall_ns"]
    if batch:
        require(row["wall_ns"] == row["ack_ns"], "missing write time")
    components = [row[key] for key in ("ack_ns", "flush_ns", "syncfs_ns")]
    require(min(components) > 0 and sum(components) == row["total_ns"], "wrong completion boundary")
    require("cache_growth" in row and "object_growth" in row, "missing growth measurement")
    if engine == "layer":
        edits = COUNT if batch else 1
        require(
            row["object_growth"] == 96 + edits * (48 + width) and row["cache_growth"] == 0,
            "wrong byte count for one complete WAL batch",
        )
    if engine == "v1_local":
        require(row["object_growth"] == 0, "local journal published unexpectedly")
    if engine == "v1_publish":
        require(
            min(row["local_fsync_ns"], row["publisher_ns"]) > 0
            and row["local_fsync_ns"] + row["publisher_ns"] <= row["flush_ns"],
            "incomplete branch publication",
        )
        require(
            all(row[name + "_received_bytes"] >= 0 for name in ("write", "drain", "publish")),
            "invalid transfer",
        )
    return row["start_ns"] + row["total_ns"]


def validate_singles(data):
    require(set(data) == set(plan.ENGINES), "wrong engine list")
    edits = list(plan.singles())
    image = bytearray(initial())
    checks = []
    for engine, results in data.items():
        require(len(results["writes"]) == len(edits), "wrong number of single edits")
        memory(engine, results)
    finish = 0
    for i, ((offset, body), order) in enumerate(zip(edits, plan.orders(len(edits)), strict=True)):
        image[offset : offset + len(body)] = body
        if (i + 1) % plan.SINGLES == 0:
            checks.append(digest(image))
        for slot, engine in enumerate(order):
            row = data[engine]["writes"][i]
            require(
                (row["index"], row["slot"], row["offset"]) == (i, slot, offset),
                "wrong single order or address",
            )
            finish = validate_row(engine, row, finish, len(body))
    for results in data.values():
        require(results["checks"] == checks, "wrong independent single image")


def validate_batches(trials):
    require(len(trials) == len(plan.ENGINES) * plan.ROUNDS, "incomplete matrix")
    finish = 0
    for index, order in enumerate(plan.orders(plan.ROUNDS)):
        image = bytearray(initial())
        expected = {name: plan.completed(image, edits) for name, _, edits in plan.batches(SEED + index)}
        for slot, engine in enumerate(order):
            trial = trials[index * len(order) + slot]
            require(
                (trial["engine"], trial["seed"]) == (engine, SEED + index), "wrong batch order or seed"
            )
            memory(engine, trial)
            require(trial["checks"] == expected, "wrong independent batch image")
            require(set(trial["jobs"]) == set(READ_NAMES + WRITE_NAMES + EDITED), "wrong jobs")
            for name in READ_NAMES + WRITE_NAMES + EDITED:
                width = int(name.split("_")[-1])
                finish = validate_row(
                    engine, trial["jobs"][name], finish, width, batch=True, write=name in WRITE_NAMES
                )


def validate(data):
    provenance(data)
    validate_crashes(data["crash"])
    validate_singles(data["single"])
    validate_batches(data["batch"])


def single(data, engine, width, field="total_ns"):
    rows = [row for row in data["single"][engine]["writes"] if row["block_bytes"] == width]
    if field == "through_fsync_ns":
        return [row["ack_ns"] + row["flush_ns"] for row in rows]
    return [row[field] for row in rows]


def batch(data, engine, name, field=None):
    if field is None:
        field = "total_ns" if name in WRITE_NAMES else "wall_ns"
    return [trial["jobs"][name][field] for trial in data["batch"] if trial["engine"] == engine]


def percentile(values, p=0.95):
    return sorted(values)[ceil(len(values) * p) - 1]


def paired(data, width, reference, field="total_ns"):
    deltas = [
        a - b
        for a, b in zip(
            single(data, "layer", width, field), single(data, reference, width, field), strict=True
        )
    ]
    low, high = interval(deltas)
    return median(deltas), low, high, sum(d < 0 for d in deltas)


def markdown(data):
    validate(data)
    lines = [
        "First prototype. A complete lost final WAL batch can go undetected after truncation."
        if data["revisions"]["baseline"] == layer_veto.OLD
        else "The current layer rejected exact-boundary truncation, a torn final byte and a changed base.",
        "",
        "| Edit | Path | Write ms | File sync ms | Guest syncfs ms | Total ms | p95 ms |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for width in WIDTHS:
        for engine in plan.ENGINES:
            values = [
                median(single(data, engine, width, key))
                for key in ("ack_ns", "flush_ns", "syncfs_ns", "total_ns")
            ]
            values.append(percentile(single(data, engine, width)))
            lines.append(
                f"| {width // 1024} KiB | {TITLES[engine]} | "
                + " | ".join(f"{v / 1e6:.3f}" for v in values)
                + " |"
            )
    lines.extend(
        [
            "",
            "| Edit | Path | Through file fsync ms | Backing growth B | Cache growth B |",
            "| --- | --- | ---: | ---: | ---: |",
        ]
    )
    for width in WIDTHS:
        for engine in plan.ENGINES:
            file_only = median(single(data, engine, width, "through_fsync_ns")) / 1e6
            objects = sum(single(data, engine, width, "object_growth"))
            cache = sum(single(data, engine, width, "cache_growth"))
            lines.append(
                f"| {width // 1024} KiB | {TITLES[engine]} | {file_only:.3f} | {objects} | {cache} |"
            )
    lines.extend(
        [
            "",
            "| Clock through | v2 minus reference | Median paired ms | 95% interval ms | Faster |",
            "| --- | --- | ---: | ---: | ---: |",
        ]
    )
    for field, name in (("through_fsync_ns", "File fsync"), ("total_ns", "Guest syncfs")):
        for width in WIDTHS:
            for key in ("v1_local", "lsvd"):
                delta, low, high, wins = paired(data, width, key, field)
                lines.append(
                    f"| {name} | {width // 1024} KiB vs {TITLES[key]} | {delta / 1e6:+.3f} | "
                    f"{low / 1e6:+.3f} to {high / 1e6:+.3f} | {wins}/{plan.SINGLES} |"
                )
    lines.extend(
        [
            "",
            "| 128 calls per batch | " + " | ".join(TITLES.values()) + " |",
            "| --- | ---: | ---: | ---: | ---: |",
        ]
    )
    for name in READ_NAMES + WRITE_NAMES + EDITED:
        values = [median(batch(data, e, name)) / 1e6 for e in plan.ENGINES]
        lines.append(f"| {name} ms | " + " | ".join(f"{v:.3f}" for v in values) + " |")
    lines.extend(
        [
            "",
            "| Batch | v2 minus v1 journal ms | v2 faster | v2 minus LSVD ms | v2 faster |",
            "| --- | ---: | ---: | ---: | ---: |",
        ]
    )
    for name in READ_NAMES + WRITE_NAMES + EDITED:
        values = [name]
        for reference in ("v1_local", "lsvd"):
            differences = [
                v2 - other
                for v2, other in zip(batch(data, "layer", name), batch(data, reference, name), strict=True)
            ]
            values.extend(
                [
                    f"{median(differences) / 1e6:+.3f}",
                    f"{sum(d < 0 for d in differences)}/{len(differences)}",
                ]
            )
        lines.append("| " + " | ".join(values) + " |")
    lines.extend(
        [
            "",
            "| Slowest batch of eight | " + " | ".join(TITLES.values()) + " |",
            "| --- | ---: | ---: | ---: | ---: |",
        ]
    )
    for name in READ_NAMES + WRITE_NAMES + EDITED:
        values = [max(batch(data, e, name)) / 1e6 for e in plan.ENGINES]
        lines.append(f"| {name} ms | " + " | ".join(f"{v:.3f}" for v in values) + " |")
    for engine in plan.ENGINES:
        peaks = [t["mount_peak_kib"] for t in data["batch"] if t["engine"] == engine]
        peaks.append(data["single"][engine]["mount_peak_kib"])
        detail = f"{TITLES[engine]} mount peak {max(peaks)} KiB."
        if engine == "layer":
            workers = [t["worker_peak_kib"] for t in data["batch"] if t["engine"] == engine]
            detail += f" Blood helper peak {max(*workers, data['single'][engine]['worker_peak_kib'])} KiB."
        lines.extend(["", detail])
    lines.extend(
        [
            "",
            "Times are medians on one guest. A negative paired change favors v2.",
            "File-only times include write and fsync. Growth sums logical file-length changes over 32 edits.",
            "LSVD flushes to objects before syncfs. Its fixed-size cache can perform I/O without growing.",
            "Single-edit intervals resample eight complete four-address blocks 20,000 times.",
            "Batch differences pair the eight same-seed trials. Their medians and counts are descriptive.",
            "Branch publication uses an extra loopback gateway. All backing storage is local.",
        ]
    )
    return "\n".join(lines)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("result", type=Path)
    print(markdown(json.loads(cli.parse_args().result.read_bytes())))
