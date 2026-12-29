"""Check alternating FUSE results and estimate paired differences in publication time.

Run with a raw alternating.py trace and --previous and --focus pointing at
the earlier and later validated Boat results. Use --save to write evidence
with source revisions for later offline analysis. Run on that file alone
to recompute the report. No VM or credentials are required for analysis.
"""

import argparse
import json
import math
import random
import re
from datetime import datetime
from pathlib import Path
from statistics import median

import alternating
import barriers
import report
from report import require
from workload import SEED, digest, initial

BLOCK = 4
DRAWS = 20_000
PAIRS = (("prior", "baseline"), ("baseline", "candidate"), ("lsvd", "candidate"))
# The lab's LSVD adapter gained the two stat fields required by the newer
# Linux mount. All four engines use the later harness in the alternating run.
STAT_FIELDS = (
    "84f42763e6cdef110cb0c4ee26e7fd76da0036ecee6f5eb4533eb3314a2ff1e9",
    "dcb78cce161def17fbb343ca8840de2799dafe9427ee05163c832a778b168b71",
)


def bind(trace, previous, focus):
    """Bind binary digests and source archives without relabeling observed times."""
    report.validate(previous)
    report.validate(focus)
    require(trace["system"] == previous["system"] == focus["system"], "different guest systems")
    archives = tuple(data["archive_sha256"]["harness"] for data in (previous, focus))
    require(archives[0] == archives[1] or archives == STAT_FIELDS, "different harnesses")
    first, second, third = (datetime.fromisoformat(data["started_utc"]) for data in (previous, focus, trace))
    require(first < second < third, "source runs must precede the alternating trace")
    for key in ("revisions", "archive_sha256", "binary_sha256"):
        require(previous[key]["lsvd"] == focus[key]["lsvd"], "different LSVD builds")
    result = dict(trace)
    for key in ("revisions", "archive_sha256", "binary_sha256"):
        fields = {"prior": previous[key]["baseline"], **focus[key]}
        if key == "binary_sha256":
            require(trace[key] == fields, "unexpected executable")
        else:
            require(key not in trace or trace[key] == fields, f"trace differs in {key}")
            result[key] = fields
    validate(result)
    return result


def validate(data):
    revisions = data["revisions"]
    require(revisions["lsvd"] == report.LSVD, "wrong LSVD revision")
    require(len(set(revisions.values())) == len(alternating.LABELS), "expected distinct revisions")
    require(data["probe_sha256"] == digest(Path(alternating.__file__).read_bytes()), "probe differs")
    for key, width in (("revisions", 40), ("archive_sha256", 64), ("binary_sha256", 64)):
        fields = data[key]
        labels = set(alternating.LABELS)
        if key == "archive_sha256":
            labels.add("harness")
        require(set(fields) == labels, f"wrong set of {key}")
        require(all(re.fullmatch(f"[a-f0-9]{{{width}}}", s) for s in fields.values()), key)
    expected = bytearray(initial())
    rows = data["rows"]
    require(len(rows) == len(alternating.LABELS) * 2 * barriers.COUNT, "wrong trace length")
    finish = 0
    for i, ((name, offset, body), labels) in enumerate(zip(barriers.trace(), alternating.orders(), strict=True)):
        expected[offset:offset + len(body)] = body
        for j, label in enumerate(labels):
            row = rows[i * len(labels) + j]
            require((row["index"], row["slot"], row["engine"]) == (i, j, label), "wrong order")
            require((row["workload"], row["offset"], row["bytes"]) == (name, offset, len(body)),
                    "different write")
            require(all(type(v) is int for k, v in row.items() if k not in ("engine", "workload")),
                    "invalid counter")
            require(row["start_ns"] >= finish, "overlapping I/O")
            times = [row[k] for k in ("ack_ns", "flush_ns", "syncfs_ns")]
            require(min(times) > 0 and sum(times) == row["total_ns"], "incorrect total")
            finish = row["start_ns"] + row["total_ns"]
            require(type(row["store_growth_bytes"]) is int, "missing growth")
            if label != "lsvd":
                require(row["local_fsync_ns"] > 0 and row["publisher_ns"] > 0
                        and row["local_fsync_ns"] + row["publisher_ns"] <= row["flush_ns"],
                        "invalid publication")
                require(min(row[k + "_received_bytes"] for k in ("write", "drain", "publish")) >= 0,
                        "invalid transfer")
    checksum = digest(expected)
    require(data["sha256"] == dict.fromkeys(alternating.LABELS, checksum), "fresh image mismatch")


def samples(data, width, field="total_ns"):
    return {label: [r[field] for r in data["rows"] if r["engine"] == label and r["bytes"] == width]
            for label in alternating.LABELS}


def interval(deltas):
    """Percentile interval by resampling whole, balanced four-address blocks."""
    require(len(deltas) == barriers.COUNT and len(deltas) % BLOCK == 0, "incomplete cycles")
    rng = random.Random(SEED)
    blocks = [deltas[i:i + BLOCK] for i in range(0, len(deltas), BLOCK)]
    medians = []
    for _ in range(DRAWS):
        values = []
        for _ in blocks:
            values.extend(rng.choice(blocks))
        medians.append(median(values))
    medians.sort()
    return medians[math.ceil(.025 * DRAWS) - 1], medians[math.ceil(.975 * DRAWS) - 1]


def summary(data):
    validate(data)
    estimates = []
    for width in (4096, 16384):
        times = samples(data, width)
        for before, after in PAIRS:
            difference = [a - b for a, b in zip(times[after], times[before], strict=True)]
            low, high = interval(difference)
            estimates.append({
                "width": width, "before": before, "after": after,
                "before_ns": median(times[before]), "after_ns": median(times[after]),
                "paired_ns": median(difference), "low_ns": low, "high_ns": high,
                "faster": sum(d < 0 for d in difference), "count": len(difference),
            })
    return estimates


def markdown(data, estimates):
    pin = {k: v[:7] for k, v in data["revisions"].items()}
    lines = [
        "| Bytes | From | To | From ms | To ms | Paired change ms | 95% interval ms | Faster |",
        "| ---: | --- | --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for row in estimates:
        fields = [str(row["width"]), pin[row["before"]], pin[row["after"]]]
        fields.extend(f"{row[k] / 1e6:.3f}" for k in ("before_ns", "after_ns", "paired_ns"))
        fields.append(f"{row['low_ns']/1e6:.3f} to {row['high_ns']/1e6:.3f}")
        fields.append(f"{row['faster']}/{row['count']}")
        lines.append("| " + " | ".join(fields) + " |")
    lines.append("")
    lines.append("Change is the median of paired differences. Negative values favor the second build.")
    lines.append("Intervals resample eight four-address blocks 20,000 times within this one guest trace.")
    return "\n".join(lines)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trace", type=Path)
    parser.add_argument("--previous", type=Path)
    parser.add_argument("--focus", type=Path)
    parser.add_argument("--save", type=Path)
    args = parser.parse_args()
    evidence = json.loads(args.trace.read_bytes())
    if args.previous or args.focus:
        if not (args.previous and args.focus):
            parser.error("supply --previous and --focus together")
        evidence = bind(evidence, json.loads(args.previous.read_bytes()), json.loads(args.focus.read_bytes()))
    stats = summary(evidence)
    print(markdown(evidence, stats))
    if args.save:
        args.save.write_text(json.dumps(evidence, indent=2) + "\n")
