"""Render one verified Linux FUSE benchmark artifact as a self-contained SVG."""

import argparse
import json
import sys
from html import escape
from pathlib import Path
from statistics import median

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bench_group_mount as bench

INK, MUTED = "#172132", "#536073"
SINGLE, GROUP = "#5944b4", "#006f64"


def draw(stats, pairs, rounds):
    maximum = max(arm["active"] for case in stats for arm in case["modes"].values())
    svg = [
        '<svg xmlns="http://www.w3.org/2000/svg" width="1240" height="866" viewBox="0 0 1240 866" '
        'role="img" aria-labelledby="title desc">',
        '<title id="title">Grouped local fsync on Linux FUSE</title>',
        '<desc id="desc">Single-threaded and grouped fsync after 4 KiB writes. Grouping also enables threaded callbacks. '
        'Bars compare median active times across paired trials. Lower is faster. '
        'This measures local completion only. It does not test remote publication or recovery after power loss.</desc>',
        '<rect width="1240" height="866" fill="#fbfcff" rx="18"/>',
        '<g font-family="Inter, -apple-system, BlinkMacSystemFont, Arial, sans-serif" '
        'style="font-variant-numeric:tabular-nums">',
    ]

    def text(x, y, value, size=17, color=INK, align="start", weight=550):
        svg.append(f'<text x="{x}" y="{y}" font-size="{size}" font-weight="{weight}" '
                   f'fill="{color}" text-anchor="{align}">{escape(str(value))}</text>')

    def bar(x, y, length, color):
        svg.append(f'<rect x="{x}" y="{y}" width="{length:.2f}" height="11" rx="4" fill="{color}"/>')

    def rule(y):
        svg.append(f'<path d="M36 {y}H1204" stroke="#d8dfea"/>')

    text(36, 55, "Grouped local fsync on Linux FUSE", 33, weight=710)
    text(36, 89, f"4 KiB write + fsync   ·   {pairs} pairs per case   ·   {rounds} rounds per trial", 18, MUTED)
    for x, label, color in ((810, "Single-threaded", SINGLE), (1032, "Group sync", GROUP)):
        bar(x, 52, 23, color)
        text(x + 32, 64, label, 18, color, weight=650)
    rule(112)
    text(36, 147, "Writers", 16, MUTED)
    text(127, 147, "Layout", 16, MUTED)
    text(282, 147, "Active time  ·  ms", 16, MUTED)
    for x, label in ((696, "Total p50"), (805, "Total p95"), (946, "Finish gap p95"),
                     (1065, "Batches"), (1204, "Group lower")):
        text(x, 147, label, 16, MUTED, "end")
    rule(165)
    for index, case in enumerate(stats):
        y = 207 + index * 92
        text(60, y + 11, case["writers"], 22, align="middle", weight=700)
        text(127, y + 10, "Same file" if case["layout"] == "same" else "One each")
        for name, dy, color in (("single", -6, SINGLE), ("group", 22, GROUP)):
            row = case["modes"][name]
            bar(282, y + dy - 11, 228, "#e6ebf2")
            bar(282, y + dy - 11, 228 * row["active"] / maximum, color)
            for x, value in (
                (599, f'{row["active"]/1e6:.1f}'),
                (696, f'{row["total"]["median"]/1e6:.2f}'),
                (805, f'{row["total"]["p95"]/1e6:.2f}'),
                (946, f'{row["finish"]["p95"]/1e6:.2f}'),
                (1065, f'{row["batches"]:g}/{row["calls"]}'),
            ):
                text(x, y + dy, value, 17, color, "end", 650)
        lower = sum(ns < 0 for ns in case["paired_ns"])
        text(1204, y - 6, f"{lower}/{pairs}", 17, INK, "end", 650)
        text(1204, y + 22, f'{median(case["paired_ns"])/1e6:+.1f} ms', 16, MUTED, "end")
        rule(y + 50)

    lines = [
        "This measures local completion only. It does not test remote publication or recovery after power loss. All times are in milliseconds.",
        "Bars show median active time per trial, summing each round from first write start to last fsync return. Lower is faster.",
        "Total includes each caller’s write and fsync. Finish gap runs from the first to the last fsync return in a round.",
        "Batches show median dirty WAL batches / fsync calls per trial. Group lower counts pairs with shorter grouped active time.",
        "Signed values give the median paired difference, grouped minus single-threaded. Grouping also enables threaded callbacks.",
    ]
    for i, line in enumerate(lines):
        text(36, 744 + i * 24, line, 16, MUTED, weight=500)
    return "\n".join([*svg, "</g></svg>", ""])


def render(data):
    bench.verify_artifact(data)
    return draw(bench.summarize(data), data["pairs"], data["rounds"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    chart = render(json.loads(args.input.read_bytes()))
    with args.output.open("x", encoding="utf-8") as stream:
        stream.write(chart)
