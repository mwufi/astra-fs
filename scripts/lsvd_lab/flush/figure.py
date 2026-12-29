"""Recreate the two diagnostics offline."""

import argparse
import json
import sys
from pathlib import Path
from statistics import median

sys.path.insert(0, str(Path(__file__).resolve().parent))
import assessment
import verify


def figures(repo, output, evidence, comparison):
    first = json.loads(evidence.read_bytes())
    matched = json.loads(comparison.read_bytes())
    verify.validate(first, repo)
    rows = assessment.validated(matched, first, repo)
    from paired_plot import Panel, current, other, quiet, ink

    stable = "#965616"
    names = [
        ("layer", "Astra local", current),
        ("lsvd", "LSVD stock", other),
        ("lsvd_durable", "LSVD + sync", stable),
    ]

    def panel(title, subtitle):
        plot = Panel(title, subtitle)
        plot.text(36, 51, title, 31, 700)
        plot.text(36, 84, subtitle, 17, 500, quiet)
        plot.rule(105)
        return plot

    def info(plot, lines):
        plot.rule(685)
        for y, line in zip((717, 746, 775), lines, strict=True):
            plot.text(36, y, line, 16, 500, quiet)

    def right(x, y, msg, color=quiet, size=16):
        view.text(x, y, msg, size, 650, color, "end")

    view = panel(
        "Where does the time go?",
        "Guest 1    /    Astra 88d1e43    /    LSVD a73bbe5    /    32 paired writes per size    /    pwrite + file fsync",
    )
    headers = (("Astra local", current), ("LSVD file backend", other))
    sections = (
        [
            ("Stable file sync", ["stable"]),
            ("FUSE round trips", ["write_dispatch", "commit_dispatch"]),
            ("Helper RPCs", ["write_transport", "commit_transport"]),
            ("WAL append + seal write", ["append", "tip"]),
            (
                "Metadata + index + adapter",
                [
                    "metadata",
                    "stage",
                    "lock_validate",
                    "marker_header",
                    "finalize",
                    "write_adapter",
                    "commit_adapter",
                ],
            ),
            ("Checksum", ["checksum"]),
        ],
        [
            ("rbd_flush", ["rbd_flush"]),
            ("rbd_write", ["rbd_write"]),
            ("FUSE round trips", ["write_dispatch", "commit_dispatch"]),
            ("Python adapter", ["write_adapter", "commit_adapter"]),
        ],
    )
    for idx, top in enumerate((145, 443)):
        title, color = headers[idx]
        key = names[idx][0] + "_probe"
        view.text(36, top, title, 20, 700, color)
        for x, width in ((340, 4096), (738, 16384)):
            view.text(x, top, f"{width // 1024} KiB    ·    µs", 17, 650, quiet)
            right(x + 364, top, "Share")
            for j, (label, components) in enumerate(sections[idx]):
                y = top + 39 + j * 38
                if x == 340:
                    view.text(36, y, label, 17, 550)
                t, share = verify.stats(first["study"]["rows"][key], width, components)
                right(x + 81, y, f"{t:,.2f}", color, 17)
                view.box(x + 101, y - 12, 183, 10, "#e3e6ee")
                view.box(x + 101, y - 12, 183 * share / 100, 10, color)
                right(x + 365, y, f"{share:.2f}%", ink)
    view.rule(402)
    info(
        view,
        (
            "Medians of elapsed times and per-edit shares are independent. FUSE round trips include scheduling and the application timer.",
            "The native checksum covered the current batch. Helper RPCs include framing, data transfer and wakeups. All intervals are disjoint.",
            "LSVD waited for buffered object writes without a file sync. The chart uses diagnostic builds, separate from the untraced results.",
        ),
    )
    (output / "flush-paths.svg").write_text(view.finish())

    view = panel(
        "What changes when LSVD syncs its objects?",
        "Guest 2    /    72 matched edits per size    /    queue depth 1    /    pwrite + file fsync    /    no filesystem-wide sync",
    )
    for width, top in ((4096, 144), (16384, 356)):
        view.text(36, top, f"{width // 1024} KiB   ·   ms", 19, 700)
        for x, label in (
            (333, "Write"),
            (481, "File fsync"),
            (624, "Total"),
            (774, "p95"),
            (919, "Worst"),
            (1114, "Astra lower"),
        ):
            right(x, top, label)
        baseline = [r["total_ns"] for r in rows["layer"] if r["width"] == width]
        for j, (key, label, color) in enumerate(names):
            y = top + 42 + 42 * j
            cohort = [r for r in rows[key] if r["width"] == width]
            ms = [r["total_ns"] / 1e6 for r in cohort]
            view.text(36, y, label, 18, 600, color)
            values = [median(r[m] / 1e6 for r in cohort) for m in ("write_ns", "fsync_ns")] + [
                median(ms),
                assessment.q(ms, 0.95),
                max(ms),
            ]
            for x, val in zip((333, 481, 624, 774, 919), values, strict=True):
                right(x, y, f"{val:.3f}", color, 18)
            if key != "layer":
                count = sum(a < b["total_ns"] for a, b in zip(baseline, cohort, strict=True))
                right(1114, y, f"{count}/72", current, 18)
        view.rule(top + 163)
    view.text(36, 568, "Inside LSVD + sync   ·   ms", 19, 700)
    for x, label in (
        (536, "rbd_flush"),
        (696, "Discovery"),
        (889, "Object sync"),
        (1114, "Directory sync"),
    ):
        right(x, 568, label)
    for width, y in ((4096, 608), (16384, 648)):
        view.text(36, y, f"{width // 1024} KiB", 18, 600, stable)
        for x, phase in zip((536, 696, 889, 1114), assessment.PHASES, strict=True):
            right(
                x,
                y,
                f"{median(r['durable'][phase] for r in rows['lsvd_durable'] if r['width'] == width) / 1e6:.3f}",
                stable,
                18,
            )
    info(
        view,
        (
            "Astra appends to an existing local log. Stock LSVD publishes a new buffered object. The additional adapter syncs that file and directory.",
            "The LSVD cache is disposable. Each object set was checked independently. All full images reopened correctly before writer close.",
            "Columns use separate medians. Guest disk barriers cannot guarantee survival of a host power failure or the loss of a machine.",
        ),
    )
    (output / "matched-file.svg").write_text(view.finish())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--evidence", type=Path, default=verify.HERE / "evidence.json")
    parser.add_argument("--comparison", type=Path, default=verify.HERE / "comparison.json")
    args = parser.parse_args()
    figures(
        args.source.resolve(strict=True), args.output.resolve(strict=True), args.evidence, args.comparison
    )
