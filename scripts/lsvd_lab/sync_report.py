#!/usr/bin/env python3
"""Verify per-write synchronization results against the trace and print timing breakdowns."""

import argparse
import json
import re
from html import escape
from math import ceil
from pathlib import Path
from statistics import median

import barriers
from report import provenance, require
from workload import digest, initial


def validate(data):
    labels = provenance(data)
    require(data["count"] == barriers.COUNT, "wrong sample count")
    require(re.fullmatch("[a-f0-9]{64}", data["probe_sha256"]), "missing probe digest")
    require(set(data["engines"]) == set(labels), "wrong engine list")
    require(set(data["diagnostics"]) == set(data["engines"]) - {"lsvd"}, "missing replay")
    image = bytearray(initial())
    expected = []
    for name, offset, body in barriers.trace():
        image[offset:offset + len(body)] = body
        expected.append((name, offset, len(body)))
    checksum = digest(image)
    for label, result in data["engines"].items():
        require(result["sha256"] == checksum, f"{label} checksum mismatch")
        require([(r["workload"], r["offset"], r["bytes"]) for r in result["writes"]] == expected,
                "wrong operation order")
        for row in result["writes"]:
            require(all(type(value) is int for key, value in row.items() if key != "workload"),
                    "invalid measurement")
            times = [row[k] for k in ("ack_ns", "flush_ns", "syncfs_ns")]
            require(min(times) > 0 and sum(times) == row["total_ns"], "wrong completion time")
            require(type(row["store_growth_bytes"]) is int, "missing storage cost")
            if label != "lsvd":
                require(0 < row["local_fsync_ns"] and 0 < row["publisher_ns"]
                        and row["local_fsync_ns"] + row["publisher_ns"] <= row["flush_ns"],
                        "inconsistent fsync")
                require(min(row[p + "_received_bytes"] for p in ("write", "drain", "publish")) >= 0,
                        "invalid traffic counter")
    for rows in data["diagnostics"].values():
        require([r["workload"] for r in rows] == [name for name, _, _ in expected],
                "incomplete diagnostic replay")
        for row in rows:
            times = row["inclusive_ns"]
            require(all(type(v) is int and v > 0 for v in times.values()), "invalid diagnostic time")
            require(times["http_patch"] >= times["gateway_patch"] > 0,
                    "missing patch operation")
            require(row["local_fsync_ns"] > 0 and row["publisher_ns"] >= times["http_patch"],
                    "inconsistent diagnostic sync")
            store = row["storage"]
            require(store["patch_read_bytes"] >= 0 and store["patch_pack_gets"] >= 0
                    and store["patch_write_bytes"] > 0 and store["patch_pack_puts"] > 0,
                    "invalid pack cost")


def milliseconds(records, field):
    return f"{median(row[field] for row in records) / 1e6:.3f}"


def route_timing(records, field):
    # A patch receipt can eliminate a tree request. A missing interval and a
    # measured zero have different meanings. Show coverage for mixed paths.
    count = sum(field in row for row in records)
    if not count:
        return "No call"
    if count < len(records):
        return f"{count} of {len(records)} writes"
    return milliseconds(records, field)


def p95(records):
    values = sorted(row["total_ns"] for row in records)
    return values[ceil(len(values) * .95) - 1] / 1e6


def markdown(data):
    lines = [
        "| Engine | Bytes | Write | Local sync | Publish | Flush | Guest syncfs | Total | p95 total |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for width in (4096, 16384):
        for label, result in data["engines"].items():
            subset = [row for row in result["writes"] if row["bytes"] == width]
            values = [label, str(width)]
            for key in ("ack", "local_fsync", "publisher", "flush", "syncfs", "total"):
                name = key + "_ns"
                values.append(milliseconds(subset, name) if name in subset[0] else "–")
            values.append(f"{p95(subset):.3f}")
            lines.append("| " + " | ".join(values) + " |")
    return "\n".join(lines)


def order_check(forward, reverse):
    """Compare runs with Astra revisions swapped, preserving each run's distribution."""
    validate(forward)
    validate(reverse)
    swap = {"baseline": "candidate", "candidate": "baseline", "lsvd": "lsvd"}
    require(set(forward["revisions"]) == set(reverse["revisions"]) == set(swap),
            "expected a three-way order check")
    require(forward["started_utc"] != reverse["started_utc"], "expected two separate runs")
    for field in ("probe_sha256", "system"):
        require(forward[field] == reverse[field], f"order check differs in {field}")
    for field in ("revisions", "archive_sha256", "binary_sha256"):
        expected = {swap.get(k, k): v for k, v in forward[field].items()}
        require(expected == reverse[field], f"order check differs in {field}")
    lines = ["| Revision | Bytes | Forward median | Reverse median | Forward p95 | Reverse p95 |",
             "| --- | ---: | ---: | ---: | ---: | ---: |"]
    for width in (4096, 16384):
        for first, second in swap.items():
            samples = [
                [row for row in data["engines"][label]["writes"] if row["bytes"] == width]
                for data, label in ((forward, first), (reverse, second))
            ]
            values = [forward["revisions"][first][:7], str(width)]
            values.extend(milliseconds(rows, "total_ns") for rows in samples)
            values.extend(f"{p95(rows):.3f}" for rows in samples)
            lines.append("| " + " | ".join(values) + " |")
    return "\n".join(lines)


def render(data):
    validate(data)
    require("candidate" in data["revisions"], "this plot requires a three-way comparison")
    svg = [
        '<svg xmlns="http://www.w3.org/2000/svg" width="1152" height="800" '
        'viewBox="0 0 1152 800" role="img" aria-labelledby="title caption">',
        '<title id="title">Synchronous publication on Boat</title>',
        '<desc id="caption">Median and p95 latency in milliseconds from one write through '
        'publication and syncfs. Includes a separate replay of Astra gateway calls.</desc>',
        '<rect width="1152" height="800" rx="20" fill="#fbfbfd"/>',
        '<g font-family="Inter, -apple-system, BlinkMacSystemFont, Arial, sans-serif">',
    ]
    add = svg.append

    def text(x, y, content, size=18, weight=500, fill="#1a2030", align="start"):
        add(f'<text x="{x}" y="{y}" fill="{fill}" font-size="{size}" font-weight="{weight}" '
            f'text-anchor="{align}" style="font-variant-numeric:tabular-nums">{escape(content)}</text>')

    engines = (("baseline", "Astra before", "#687893"), ("candidate", "Astra after", "#5432b8"),
               ("lsvd", "LSVD", "#006e61"))
    text(36, 51, "One write, one publication, one disk barrier", 33, 700)
    text(1114, 48, "Lower is faster", 18, 500, "#4a5063", "end")
    text(36, 83, f"Milliseconds per operation   /   {data['count']} writes per size   /   "
         "one Boat VM   /   local object stores", 18, 500, "#50566d")
    add('<path d="M36 102H1116" stroke="#d6d9e3"/>')
    text(36, 137, "Engine", 16, 650)
    text(314, 137, "Median time to completion", 16, 650)
    for x, name in ((752, "Median"), (850, "p95"), (992, "Local fsync"), (1110, "Publish")):
        text(x, 137, name, 16, 650, align="end")
    rows = {(key, width): [r for r in data["engines"][key]["writes"] if r["bytes"] == width]
            for key, _, _ in engines for width in (4096, 16384)}
    largest = max(median(r["total_ns"] for r in sample) for sample in rows.values())
    y = 170
    for width in (4096, 16384):
        text(36, y, f"{width // 1024} KiB", 16, 700, "#525873")
        y += 34
        for key, title, color in engines:
            sample = rows[key, width]
            total = median(r["total_ns"] for r in sample)
            text(36, y, title, 18, 650, color)
            text(179, y, data["revisions"][key][:7], 16, 500, color)
            add(f'<rect x="314" y="{y-17}" width="{334*total/largest:.2f}" height="17" '
                f'rx="3" fill="{color}"/>')
            text(752, y, f"{total/1e6:.2f}", 19, 700, color, "end")
            text(850, y, f"{p95(sample):.2f}", 18, 500, color, "end")
            for x, field in ((992, "local_fsync_ns"), (1110, "publisher_ns")):
                value = milliseconds(sample, field) if key != "lsvd" else "–"
                text(x, y, value, 18, 500, color, "end")
            y += 39
        y += 8
    text(36, 497, "Astra’s local fsync and publisher are parts of the full time. Each column is summarized independently.",
         16, 500, "#434962")
    add('<path d="M36 521H1116" stroke="#d6d9e3"/>')
    text(36, 560, "Inside a 4 KiB publication", 24, 700)
    text(1110, 560, "Separate Astra replay  ·  median ms", 16, 500, "#50566d", "end")
    labels = (("http_head", "Head lookup"), ("http_patch", "Patch request"),
              ("gateway_patch", "Inside gateway patch"), ("http_tree", "Tree reload"))
    for i, (_, column) in enumerate(labels):
        text(428 + 226 * i, 602, column, 16, 650, align="end")
    for j, (key, title, color) in enumerate(engines[:2]):
        sample = [row["inclusive_ns"] for row in data["diagnostics"][key]
                  if row["workload"] == "spread_4096"]
        y = 641 + 38 * j
        text(36, y, title, 18, 650, color)
        for i, (field, _) in enumerate(labels):
            text(428 + 226 * i, y, route_timing(sample, field), 18, 650, color, "end")
    add('<path d="M36 712H1116" stroke="#d6d9e3"/>')
    text(36, 744, "Gateway work is included in the patch request. LSVD flushes a block image without a branch or file tree.",
         16, 500, "#434962")
    text(36, 772, "Each write was read back. A fresh process verified the full 64 MiB image after the last publication.",
         16, 500, "#434962")
    add("</g></svg>")
    return "\n".join(svg) + "\n"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path)
    parser.add_argument("--svg", type=Path)
    parser.add_argument("--reverse", type=Path, help="second run with Astra revisions swapped")
    args = parser.parse_args()
    evidence = json.loads(args.path.read_bytes())
    if args.svg:
        args.svg.write_text(render(evidence))
    else:
        validate(evidence)
    print(markdown(evidence))
    if args.reverse:
        print(order_check(evidence, json.loads(args.reverse.read_bytes())))
