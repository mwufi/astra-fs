"""Plot individual publication timings in both Astra orders and paired batches."""

import argparse
import json
from html import escape
from pathlib import Path
from statistics import median

import report
import sync_report
from report import require

ink, quiet, prior, current, other, better, slower = (
    "#171c2b",
    "#535c70",
    "#536882",
    "#5833bd",
    "#00746a",
    "#126655",
    "#9e2730",
)


class Panel:
    """Consistent, accessible layout for the two paired evidence views."""

    def __init__(self, title, caption):
        self.svg = [
            '<svg xmlns="http://www.w3.org/2000/svg" width="1152" height="800" viewBox="0 0 1152 800" role="img" aria-labelledby="title caption">',
            f'<title id="title">{escape(title)}</title>',
            f'<desc id="caption">{escape(caption)}</desc>',
            '<rect width="1152" height="800" fill="#fbfbfd" rx="20"/>',
            '<g font-family="Inter, -apple-system, BlinkMacSystemFont, Arial, sans-serif">',
        ]

    def text(self, x, y, label, size=18, weight=500, color=ink, anchor="start"):
        self.svg.append(
            f'<text x="{x}" y="{y}" font-weight="{weight}" font-size="{size}" fill="{color}" '
            f'text-anchor="{anchor}" style="font-variant-numeric:tabular-nums">{escape(str(label))}</text>'
        )

    def box(self, x, y, w, h, color, rad=6):
        self.svg.append(f'<rect x="{x}" y="{y}" width="{w:.2f}" height="{h}" fill="{color}" rx="{rad}"/>')

    def rule(self, y):
        self.svg.append(f'<path d="M36 {y}H1116" stroke="#d6d9e3"/>')

    def finish(self):
        return "\n".join([*self.svg, "</g></svg>", ""])


def render(sync, reverse_sync, batches):
    sync_report.order_check(sync, reverse_sync)
    report.validate(batches)
    for field in ("system", "revisions", "archive_sha256", "binary_sha256"):
        require(sync[field] == batches[field], f"sync and batch differ in {field}")
    require(batches["rounds"] == 6, "expected all six batch permutations")
    before, after, lsvd = (batches["revisions"][key][:7] for key in ("baseline", "candidate", "lsvd"))
    panel = Panel(
        "Publishing Astra edits on Boat",
        f"Medians for Astra {before}, Astra {after} and LSVD {lsvd} on one Boat guest. "
        "Individual writes were measured in both execution orders. Batch trials ran all six permutations. "
        "Time includes publication and a guest disk barrier. Object growth measures file sizes including metadata.",
    )
    text, box, rule = panel.text, panel.box, panel.rule

    def single(width, reverse, field):
        data = reverse_sync if reverse else sync
        labels = ("candidate", "baseline", "lsvd") if reverse else ("baseline", "candidate", "lsvd")
        return [
            [row[field] for row in data["engines"][key]["writes"] if row["bytes"] == width]
            for key in labels
        ]

    def stored(width):
        return [
            fwd + rev
            for fwd, rev in zip(
                single(width, False, "store_growth_bytes"),
                single(width, True, "store_growth_bytes"),
                strict=True,
            )
        ]

    def batch(task, field):
        return [report.samples(batches, key, task, field) for key in ("baseline", "candidate", "lsvd")]

    def heading(y, title, storage=False):
        text(36, y, title, 19, 700)
        for x, column, color in (
            (457, "Before", prior),
            (589, "After", current),
            (732, "Change", quiet),
            (864, "LSVD", other),
        ):
            text(x, y, column, 16, 650, color, "end")
        text(1113, y, "Smaller than before" if storage else "Faster than before", 16, 650, quiet, "end")

    def row(y, title, series, storage=False):
        scale = 1024 if storage else 1e6
        values = [median(seq) / scale for seq in series]
        base, candidate, comparison = values
        n = len(series[0])
        wins = sum(new < old for old, new in zip(*series[:2], strict=True))
        delta = (candidate / base - 1) * 100
        color = better if delta < -0.05 else slower if delta > 0.05 else quiet
        text(36, y, title)
        for x, val, fill in ((457, base, prior), (589, candidate, current), (864, comparison, other)):
            text(x, y, f"{val:,.2f}", 18, 650 if x == 589 else 500, fill, "end")
        box(
            634,
            y - 20,
            101,
            27,
            "#e0f2eb" if color == better else "#fce8eb" if color == slower else "#eef1f6",
        )
        change = "0.0%" if abs(delta) < 0.05 else f"{delta:+.1f}%".replace("-", "−")
        text(685, y - 1, change, 16, 700, color, "middle")
        box(925, y - 12, 102, 11, "#e3e6ef")
        if wins:
            box(925, y - 12, 102 * wins / n, 11, current)
        text(1111, y, f"{wins}/{n}", 17, 550, current, "end")

    text(36, 51, "Publishing Astra edits on Boat", 33, 700)
    text(1113, 48, "Lower is better", 18, 550, quiet, "end")
    text(
        36,
        82,
        f"Astra {before}  →  {after}   /   LSVD {lsvd}   /   one VM   /   64 MiB image   /   queue depth one",
        18,
        500,
        quiet,
    )
    rule(103)
    heading(137, "One write through syncfs · ms")
    for y, width, reverse in (
        (177, 4096, False),
        (214, 4096, True),
        (251, 16384, False),
        (288, 16384, True),
    ):
        first = after if reverse else before
        row(y, f"{width // 1024} KiB  ·  {first} ran first", single(width, reverse, "total_ns"))
    rule(312)
    heading(346, "128 writes through syncfs · ms")
    for y, title, workload in (
        (385, "Spread 4 KiB", "spread_4096"),
        (422, "Spread 16 KiB", "spread_16384"),
        (459, "One 4 KiB block", "hot_4096"),
    ):
        row(y, title, batch(workload, "published_ns"))
    rule(484)
    heading(517, "Object growth · KiB", True)
    row(556, "One write  ·  4 KiB", stored(4096), True)
    row(593, "One write  ·  16 KiB", stored(16384), True)
    row(630, "128 writes  ·  spread 4 KiB", batch("spread_4096", "store_growth_bytes"), True)
    row(667, "128 writes  ·  spread 16 KiB", batch("spread_16384", "store_growth_bytes"), True)
    rule(692)
    text(
        36,
        722,
        "Times are medians through publication and the guest disk barrier. Only the Astra order switches in the top panel.",
        16,
        500,
        quiet,
    )
    text(
        36,
        749,
        "Each batch comparison ran all six engine orders. A fresh reader checked each batch and each final single-write image.",
        16,
        500,
        quiet,
    )
    text(
        36,
        776,
        "Growth includes stored metadata and excludes local caches. Single-write growth pools both orders. No cloud storage.",
        16,
        500,
        quiet,
    )

    return panel.finish()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("sync", "reverse", "batch", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    args = parser.parse_args()
    chart = render(*(json.loads(path.read_bytes()) for path in (args.sync, args.reverse, args.batch)))
    args.output.write_text(chart)
