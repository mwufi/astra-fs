#!/usr/bin/env python3
"""Render a portable SVG from validated, paired Boat benchmark evidence."""

import argparse
import json
import math
from html import escape
from pathlib import Path

import report

COLUMNS = (
    ("baseline", "Astra before", "#687893", 818),
    ("candidate", "Astra after", "#5432b8", 951),
    ("lsvd", "LSVD", "#006e61", 1084),
)
GROUPS = (
    ("READS", "wall_ns", (
        ("First pass · 4 KiB", "first_4096"),
        ("Repeat · 4 KiB", "repeat_4096"),
        ("First pass · 16 KiB", "first_16384"),
        ("Repeat · 16 KiB", "repeat_16384"),
    )),
    ("WRITE CALLS", "wall_ns", (
        ("Spread · 4 KiB", "spread_4096"),
        ("Spread · 16 KiB", "spread_16384"),
        ("One block · 4 KiB", "hot_4096"),
    )),
    ("WRITES WITH PUBLICATION", "published_ns", (
        ("Spread · 4 KiB", "spread_4096"),
        ("Spread · 16 KiB", "spread_16384"),
        ("One block · 4 KiB", "hot_4096"),
    )),
)


def render(data, replicate=None):
    data = report.paired(data, replicate)
    if "candidate" not in data["revisions"]:
        raise ValueError("this plot requires a three-way comparison")
    svg = [
        '<svg xmlns="http://www.w3.org/2000/svg" width="1152" height="800" '
        'viewBox="0 0 1152 800" role="img" aria-labelledby="title caption">',
        '<title id="title">Astra FS and LSVD on Boat</title>',
        '<desc id="caption">Median time in milliseconds per batch of 128 calls on a '
        'logarithmic scale. Each row has the exact times for both Astra revisions and LSVD.</desc>',
        '<rect width="1152" height="800" rx="20" fill="#fbfbfd"/>',
        '<g font-family="Inter, -apple-system, BlinkMacSystemFont, Arial, sans-serif">',
    ]
    add = svg.append

    def text(x, y, content, *, fill="#1a2030", size=18, weight=500, align="start"):
        add(f'<text x="{x}" y="{y}" fill="{fill}" font-size="{size}" font-weight="{weight}" '
            f'text-anchor="{align}" style="font-variant-numeric:tabular-nums">{escape(content)}</text>')

    def marker(key, x, y, color):
        if key == "lsvd":
            add(f'<path d="M{x} {y-6} l6 6 -6 6 -6 -6Z" fill="{color}"/>')
        elif key == "candidate":
            add(f'<circle cx="{x}" cy="{y}" r="5.5" fill="{color}"/>')
        else:
            add(f'<rect x="{x-4.5}" y="{y-4.5}" width="9" height="9" rx="1" fill="{color}"/>')

    text(36, 51, "Astra FS and LSVD on Boat", size=33, weight=700)
    text(1114, 48, "Lower is faster", size=18, fill="#4a5063", align="end")
    rounds = "1 round" if data["rounds"] == 1 else f"{data['rounds']} rounds"
    if replicate is not None:
        rounds += " per VM on two VMs"
    text(36, 82,
         f"Median milliseconds per 128 calls   /   {rounds}   /   "
         "one request at a time   /   64 MiB image", fill="#50566d")
    add('<path d="M36 102H1116" stroke="#d6d9e3"/>')
    text(36, 138, "Workload", size=16, weight=600)
    text(284, 128, "Batch time in ms · logarithmic scale", size=15, fill="#596079")
    for key, label, color, x in COLUMNS:
        marker(key, x - (62 if key == "lsvd" else 104), 125, color)
        text(x, 131, label, fill=color, size=15, weight=650, align="end")
        text(x, 152, data["revisions"][key][:7], fill=color, size=14, align="end")

    values = {
        (name, metric, key): report.summary(data, key, name, metric) / 1e6
        for _, metric, group in GROUPS for _, name in group for key, *_ in COLUMNS
    }
    low = math.floor(math.log10(min(values.values())))
    high = max(low + 1, math.ceil(math.log10(max(values.values()))))

    def axis(value):
        return round(286 + 373 * (math.log10(value) - low) / (high - low), 2)

    for exponent in range(low, high + 1):
        x = axis(10 ** exponent)
        add(f'<path d="M{x} 164V701" stroke="#d6d9e3" stroke-dasharray="3 6"/>')
        text(x, 152, f"{10 ** exponent:g}", size=14, fill="#596079", align="middle")
    y = 193
    for label, metric, group in GROUPS:
        text(36, y, label, size=14, weight=700, fill="#525873")
        y += 34
        for title, name in group:
            text(36, y, title)
            center = y - 6
            add(f'<path d="M278 {center}H668" stroke="#e3e5ef" stroke-width="1.5"/>')
            for i, (key, _, color, x) in enumerate(COLUMNS):
                value = values[name, metric, key]
                marker(key, axis(value), center + (i - 1) * 8, color)
                text(x, y, f"{value:,.2f}", fill=color,
                     weight=700 if key == "candidate" else 500, align="end")
            y += 40
        y += 12

    add('<path d="M36 721H1116" stroke="#d6d9e3"/>')
    text(36, 750, "Acknowledged writes can remain in memory. Publication includes the batch, flush and guest syncfs.",
         size=16, fill="#434962")
    text(36, 774, "Each barrier was checked from a fresh reader outside the timer. Each comparison used one local guest disk.",
         size=16, fill="#434962")
    add("</g></svg>")
    return "\n".join(svg) + "\n"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("results", type=Path)
    parser.add_argument("svg", type=Path)
    parser.add_argument("--replicate", type=Path)
    args = parser.parse_args()
    other = json.loads(args.replicate.read_bytes()) if args.replicate else None
    args.svg.write_text(render(json.loads(args.results.read_bytes()), other))
