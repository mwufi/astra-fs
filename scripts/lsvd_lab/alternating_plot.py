"""Plot the matched per-address publication trace, independently of the full batch comparison."""

import argparse
import json
from math import ceil
from pathlib import Path
from statistics import median

import alternating_report as stats
from paired_plot import Panel, better, current, other, prior, quiet, slower


def signed(value):
    return f"{value:+.2f}".replace("-", "−")


def intervals(panel, estimates):
    # Pairwise changes among Astra builds use a common symmetric axis. The LSVD
    # gap would compress them, so show all four engines on a second absolute axis.
    rows = sorted(
        (r for r in estimates if r["before"] != "lsvd"),
        key=lambda r: (r["before"] == "baseline", r["width"]),
    )
    limit = max(1, ceil(max(abs(r[k]) for r in rows for k in ("low_ns", "high_ns")) / 1e6))
    text = panel.text
    text(36, 136, "Astra revisions", 17, 650)
    for x, name in (
        (269, "Edit"),
        (360, "From"),
        (442, "To"),
        (825, "Paired Δ"),
        (1018, "95% interval"),
        (1114, "Faster"),
    ):
        text(x, 136, name, 16, 650, quiet, "end")
    text(603, 136, "Change in time · ms", 16, 650, quiet, "middle")
    for side in (-1, 0, 1):
        x = 603 + side * 126
        panel.svg.append(f'<path d="M{x} 153V324" stroke="{quiet if not side else "#d6d9e3"}"/>')
        label = f"{side * limit:+d}".replace("-", "−") if side else "0"
        text(x, 347, label, 15, 500, quiet, "middle")
    for i, row in enumerate(rows):
        y = 182 + i * 42
        text(36, y, f"{row['from_pin']} → {row['to_pin']}", 17, 600)
        text(269, y, f"{row['width'] // 1024} KiB", 16, 500, quiet, "end")
        for x, field in ((360, "before_ns"), (442, "after_ns")):
            text(x, y, f"{row[field] / 1e6:.2f}", 17, 550, quiet, "end")
        low, change, high = (row[k] / 1e6 for k in ("low_ns", "paired_ns", "high_ns"))
        c = better if high < 0 else slower if low > 0 else quiet
        left, point, right = (603 + t * 126 / limit for t in (low, change, high))
        panel.svg.append(
            f'<path d="M{left:.2f} {y - 6}H{right:.2f}" stroke="{c}" stroke-width="4" stroke-linecap="round"/>'
        )
        panel.svg.append(
            f'<circle cx="{point:.2f}" cy="{y - 6}" r="6" fill="{c}" stroke="white" stroke-width="1"/>'
        )
        text(825, y, signed(change), 18, 700, c, "end")
        text(1018, y, f"{signed(low)} to {signed(high)}", 16, 550, c, "end")
        text(1114, y, f"{row['faster']}/{row['count']}", 16, 600, c, "end")
    text(36, 347, "Negative values favor the second build.", 16, 500, quiet)


def timeline(panel, data, estimates):
    colors = {"prior": "#bd601a", "baseline": prior, "candidate": current, "lsvd": other}
    times = {}
    for width in (4096, 16384):
        for label, values in stats.samples(data, width).items():
            times[label, width] = [
                median(values[i : i + stats.BLOCK]) / 1e6 for i in range(0, len(values), stats.BLOCK)
            ]
    ymax = max(4, 4 * ceil(max(max(t) for t in times.values()) / 4))
    text = panel.text
    text(36, 402, "Median ms per four addresses", 22, 700)
    for x, label in zip((495, 643, 791, 948), colors, strict=True):
        name = data["revisions"][label][:7]
        panel.box(x, 389, 12, 12, colors[label], 3)
        text(x + 21, 402, ("LSVD " if label == "lsvd" else "") + name, 16, 600, colors[label])
    for left, width in ((80, 4096), (650, 16384)):
        row = next(s for s in estimates if s["before"] == "lsvd" and s["width"] == width)
        text(left, 443, f"{width // 1024} KiB", 17, 700)
        text(
            left + 460,
            443,
            f"LSVD {row['before_ns'] / 1e6:.2f}   ·   {row['to_pin']} {row['after_ns'] / 1e6:.2f} ms",
            16,
            600,
            quiet,
            "end",
        )
        for i in range(5):
            y = 627 - 40 * i
            panel.svg.append(f'<path d="M{left} {y}h460" stroke="#d6d9e3"/>')
            text(left - 13, y + 5, int(ymax * i / 4), 14, 500, quiet, "end")
        for i in range(8):
            text(round(left + 460 * i / 7), 652, str(i + 1), 14, 500, quiet, "middle")
        for label, color in colors.items():
            points = [
                (left + 460 * i / 7, 627 - 160 * v / ymax) for i, v in enumerate(times[label, width])
            ]
            coords = " ".join(f"{x:.2f},{y:.2f}" for x, y in points)
            panel.svg.append(
                f'<polyline points="{coords}" stroke="{color}" stroke-width="2.5" fill="none"/>'
            )
            for x, y in points:
                panel.svg.append(f'<circle cx="{x:.2f}" cy="{y:.2f}" r="3.5" fill="{color}"/>')
        text(left + 230, 681, "Four-address block in execution order", 15, 500, quiet, "middle")


def render(data):
    estimates = stats.summary(data)
    for row in estimates:
        row["from_pin"] = data["revisions"][row["before"]][:7]
        row["to_pin"] = data["revisions"][row["after"]][:7]
    panel = Panel(
        "One write at a time on Boat",
        "Each of four engines wrote and published each address before the next address. "
        "Paired differences and intervals are in milliseconds. The lower panels track absolute times in the same trace.",
    )
    panel.text(36, 51, "One write at a time on Boat", 33, 700)
    panel.text(1113, 48, "One VM  ·  local storage", 18, 550, quiet, "end")
    panel.text(
        36,
        82,
        "Each edit rotates through three Astra builds and LSVD. Timing includes publication and the guest disk barrier.",
        18,
        500,
        quiet,
    )
    panel.rule(103)
    intervals(panel, estimates)
    panel.rule(371)
    timeline(panel, data, estimates)
    panel.rule(703)
    panel.text(
        36,
        733,
        "From and To are medians in milliseconds. Paired Δ is the median difference at the same address. Each size has 32 pairs.",
        16,
        500,
        quiet,
    )
    panel.text(
        36,
        759,
        "Exploratory intervals resample eight balanced blocks 20,000 times. An interval that spans zero leaves the direction uncertain.",
        16,
        500,
        quiet,
    )
    panel.text(
        36,
        785,
        "All four 64 MiB images passed a fresh read using only stored objects. The lower headings give full-trace medians by edit size.",
        16,
        500,
        quiet,
    )
    return panel.finish()


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("trace", type=Path)
    cli.add_argument("output", type=Path)
    args = cli.parse_args()
    args.output.write_text(render(json.loads(args.trace.read_bytes())))
