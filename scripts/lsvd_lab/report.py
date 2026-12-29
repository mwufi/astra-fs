#!/usr/bin/env python3
"""Validate full paired evidence offline before summarizing successful batches."""

import argparse
import json
import re
from pathlib import Path
from statistics import median

from workload import COUNT, SEED, SIZE, expected, order, reads, writes

LSVD = "a73bbe5d52f3375104fb2363775f1a81323e7852"


def require(value, message):
    if not value:
        raise ValueError(message)


def provenance(result):
    labels = ["lsvd", "baseline"]
    if "candidate" in result["revisions"]:
        labels.append("candidate")
    for key, length in (("revisions", 40), ("archive_sha256", 64), ("binary_sha256", 64)):
        fields = result[key]
        keys = [*labels, "harness"] if key == "archive_sha256" else labels
        require(set(fields) == set(keys), f"wrong set of {key}")
        require(all(re.fullmatch("[a-f0-9]{%d}" % length, v) for v in fields.values()), key)
    require(result["revisions"]["lsvd"] == LSVD, "unexpected LSVD revision")
    return labels


def validate(result):
    labels = provenance(result)
    rounds = result["rounds"]
    require(type(rounds) is int and 1 <= rounds <= 12, "invalid rounds")
    require(result["image_bytes"] == SIZE, "image size differs")
    require(set(result["recovery"]) == set(labels[1:]), "missing recovery probe")
    for probe in result["recovery"].values():
        require(probe["sqlite_synchronous"] == 2, "expected SQLite synchronous=FULL")
        evidence = probe["survived_sigkill"]
        require(type(evidence["write"]) is bool, "missing unsynced write result")
        for mode in ("fsync", "fdatasync", "sync", "dsync", "close"):
            require(evidence[mode] is True, f"lost {mode} data")
    trials = result["trials"]
    require(len(trials) == len(labels) * rounds, "incomplete run")
    workloads = {name: block for name, block, _ in reads(SEED)}
    changes = {name: block for name, block, _ in writes(SEED)}
    workloads.update(changes)
    for i, batch in enumerate(order(labels, rounds)):
        checks = expected(SEED + i)
        for j, engine in enumerate(batch):
            trial = trials[i * len(batch) + j]
            require((trial["engine"], trial["seed"]) == (engine, SEED + i), "wrong test order")
            require(trial["sha256"] == checks, f"data mismatch in {engine}, round {i + 1}")
            require(set(trial["workloads"]) == set(workloads), "missing workload")
            for name, row in trial["workloads"].items():
                require(row["operations"] == COUNT and row["block_bytes"] == workloads[name],
                        "wrong operation shape")
                require(all(type(value) is int for value in row.values()), "invalid counter")
                require(0 < row["p50_ns"] <= row["p95_ns"] <= row["p99_ns"] <= row["wall_ns"],
                        "invalid latency percentiles")
                if name in changes:
                    require(0 < row["flush_ns"] and 0 < row["syncfs_ns"], "absent flush")
                    require(row["published_ns"] == row["wall_ns"] + row["flush_ns"] + row["syncfs_ns"],
                            "publication cost mismatch")
                    require(type(row["store_growth_bytes"]) is int, "missing object growth")
                    if engine != "lsvd":
                        require(row["local_fsync_ns"] > 0 and row["publisher_ns"] > 0
                                and row["local_fsync_ns"] + row["publisher_ns"] <= row["flush_ns"],
                                "absent publication")
                        for phase in ("write", "drain", "publish"):
                            require(row[phase + "_received_bytes"] >= 0, "invalid byte counter")


def paired(data, replicate=None):
    """Validate each guest independently before combining like-for-like runs."""
    validate(data)
    if replicate is None:
        return data
    validate(replicate)
    for key in ("revisions", "archive_sha256", "binary_sha256", "rounds"):
        require(data[key] == replicate[key], f"replicate differs in {key}")
    require(data.get("started_utc") != replicate.get("started_utc"), "expected distinct runs")
    return {**data, "trials": data["trials"] + replicate["trials"]}


def samples(result, engine, name, metric):
    # Each per-engine series remains in matching (guest, seed) order.
    return [row["workloads"][name][metric] for row in result["trials"]
            if row["engine"] == engine]


def summary(result, engine, name, metric):
    return median(samples(result, engine, name, metric))


def wins(result, name, metric, competitor):
    candidate = samples(result, "candidate", name, metric)
    target = samples(result, competitor, name, metric)
    faster = sum(c < t for c, t in zip(candidate, target, strict=True))
    return f"{faster}/{len(target)}"


def markdown(result):
    labels = ["baseline", "candidate", "lsvd"] if "candidate" in result["revisions"] else [
        "baseline", "lsvd"
    ]
    header = ["Batch", *labels]
    if "candidate" in labels:
        header.extend(["Faster than baseline", "Faster than LSVD"])
    lines = ["| " + " | ".join(header) + " |", "| --- |" + " ---: |" * (len(header) - 1)]
    for name, row in result["trials"][0]["workloads"].items():
        for metric, operation in (("wall_ns", "calls"), ("published_ns", "through publication")):
            if metric in row:
                values = [f"{summary(result, engine, name, metric) / 1e6:.2f}" for engine in labels]
                if "candidate" in labels:
                    values.extend(wins(result, name, metric, other) for other in ("baseline", "lsvd"))
                lines.append(f"| {name} {operation} (ms) | " + " | ".join(values) + " |")
    return "\n".join(lines)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path)
    parser.add_argument("--replicate", type=Path)
    args = parser.parse_args()
    other = json.loads(args.replicate.read_bytes()) if args.replicate else None
    print(markdown(paired(json.loads(args.path.read_bytes()), other)))
