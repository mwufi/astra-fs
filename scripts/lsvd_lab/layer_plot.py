"""Render the local layer timing, batch and recovery figures from verified traces."""

import argparse
import json
from pathlib import Path
from statistics import median

import layer_report as report
import layer_veto
import layer_workload as plan
from paired_plot import Panel, better, current, ink, other, prior, quiet, slower

COLORS = {"v1_local": prior, "layer": current, "lsvd": other, "v1_publish": "#965616"}


def heading(data, title, caption):
    panel = Panel(title, caption)
    panel.text(36, 51, title, 32, 700)
    pins = data["revisions"]
    if pins["baseline"].startswith("26d60c3"):
        panel.text(1115, 47, "First prototype  ·  known log rollback fault", 17, 650, slower, "end")
    else:
        panel.text(1115, 47, "Local layer prototype", 17, 550, quiet, "end")
    panel.text(
        36,
        82,
        f"Astra {pins['baseline'][:7]}  /  LSVD {pins['lsvd'][:7]}  /  64 MiB image  /  one Boat VM  /  local storage  /  direct FUSE  /  queue depth 1",
        18,
        500,
        quiet,
    )
    panel.rule(105)
    return panel


def info(panel, lines):
    panel.rule(693)
    for y, line in zip((722, 749, 776), lines, strict=True):
        panel.text(36, y, line, 16, 500, quiet)


def label(panel, x, y, content, *, color=quiet, size=16):
    panel.text(x, y, content, size, 650, color, "end")


def value(panel, x, y, nanos, color=ink):
    panel.text(x, y, f"{nanos / 1e6:,.3f}", 18, 650 if color == current else 500, color, "end")


def faster(panel, y, baseline, subject):
    wins = sum(s < b for s, b in zip(subject, baseline, strict=True))
    panel.box(954, y - 12, 87, 10, "#e0e5ee")
    if wins:
        panel.box(954, y - 12, 87 * wins / len(subject), 10, current)
    panel.text(1115, y, f"{wins}/{len(subject)}", 17, 600, current, "end")


def edits(data):
    panel = heading(
        data,
        "One edit through both barriers",
        "Median durations in milliseconds by engine and edit size. Each edit ends with a guest filesystem barrier.",
    )
    for y, width in ((139, 4096), (346, 16384)):
        panel.text(36, y, f"{width // 1024} KiB  ·  median ms", 19, 700)
        for x, title in (
            (328, "Write"),
            (461, "File fsync"),
            (612, "Disk syncfs"),
            (750, "Total"),
            (881, "p95 total"),
            (1115, "v2 faster"),
        ):
            label(panel, x, y, title)
        for i, engine in enumerate(plan.ENGINES):
            row = y + 38 + i * 36
            c = COLORS[engine]
            panel.text(36, row, report.TITLES[engine], 18, 600, c)
            for x, key in ((328, "ack_ns"), (461, "flush_ns"), (612, "syncfs_ns"), (750, "total_ns")):
                value(panel, x, row, median(report.single(data, engine, width, key)), c)
            full = report.single(data, engine, width)
            value(panel, 881, row, report.percentile(full), c)
            if engine in ("v1_local", "lsvd"):
                faster(panel, row, full, report.single(data, "layer", width))
        panel.rule(y + 171)
    panel.text(36, 553, "v2 minus reference  ·  paired differences", 19, 700)
    for x in (716, 1114):
        label(panel, x, 553, "4 KiB  ·  ms" if x == 716 else "16 KiB  ·  ms")
    for row, key in ((601, "v1_local"), (650, "lsvd")):
        panel.text(36, row, report.TITLES[key], 18, 650, COLORS[key])
        for x, width in zip((716, 1114), report.WIDTHS, strict=True):
            delta, low, high, _ = report.paired(data, width, key)
            c = better if high < 0 else slower if low > 0 else quiet
            text = f"{delta / 1e6:+.3f}     [{low / 1e6:+.3f}, {high / 1e6:+.3f}]".replace("-", "−")
            label(panel, x, row, text, size=18, color=c)
    info(
        panel,
        (
            "The v2 log needs the original base file. LSVD flushes to local objects. Astra v1 branch adds loopback publication.",
            "32 edits per size. Columns are summarized separately. Negative paired changes favor v2. Each size has eight balanced blocks.",
            "95% intervals resample whole blocks 20,000 times on this guest. A separate reader checked every full image after each size.",
        ),
    )
    return panel.finish()


def batches(data):
    panel = heading(
        data,
        "128 calls per mounted batch",
        "Median elapsed milliseconds across eight rounds, including both barriers for writes.",
    )
    y = 141
    panel.text(36, y, "Median ms", 18, 700)
    for x, key, name in zip(
        (434, 590, 739, 921),
        plan.ENGINES,
        ("v1 journal", "v2 WAL", "LSVD objects", "v1 branch"),
        strict=True,
    ):
        label(panel, x, y, name, color=COLORS[key])
    label(panel, 1115, y, "v2 time < LSVD")
    names = {
        "first": "First read",
        "repeat": "Repeat read",
        "spread": "Scattered",
        "overwrite": "Overwrites",
        "edited": "Edited read",
    }
    rows = (184, 223, 262, 301, 382, 421, 460, 499, 580, 619)
    for y, job in zip(rows, report.READ_NAMES + report.WRITE_NAMES + report.EDITED, strict=True):
        kind, size = job.split("_")
        panel.text(36, y, f"{names[kind]}  ·  {int(size) // 1024} KiB", 18, 550)
        for x, key in zip((434, 590, 739, 921), plan.ENGINES, strict=True):
            value(panel, x, y, median(report.batch(data, key, job)), COLORS[key])
        faster(panel, y, report.batch(data, "lsvd", job), report.batch(data, "layer", job))
    for y, title in (
        (346, "128 writes  →  file fsync  →  guest syncfs"),
        (544, "After 512 edits  ·  read back the scattered addresses"),
    ):
        panel.box(29, y - 23, 1094, 31, "#e9edf5")
        panel.text(36, y, title, 17, 650, quiet)
    panel.text(
        36,
        666,
        "Each engine served eight fresh mounts. Each group of four rounds balanced every engine position and predecessor.",
        16,
        500,
        quiet,
    )
    info(
        panel,
        (
            "First reads start with empty application caches. The Linux page cache can be warm. Repeat reads use the same addresses.",
            "Overwrites revisit 16 of the scattered addresses eight times each. Fresh readers verified all 128 full write checkpoints.",
            "The WAL needs the original local file. LSVD drains to local objects. A published v1 branch is a separate completion contract.",
        ),
    )
    return panel.finish()


def recovery(data):
    panel = heading(
        data,
        "Recovery after killing the mount",
        "Full-image checks after SIGKILL and Linux resident memory peaks for the persistent processes.",
    )
    checks = plan.crash_checks()
    rows = {(r["engine"], r["mode"]): r for r in data["crash"]}
    panel.text(36, 140, "Writer stopped after", 18, 700)
    columns = (
        ("v1_local", 350, "v1 journal"),
        ("layer", 519, "v2 WAL"),
        ("lsvd", 688, "LSVD objects"),
        ("lsvd", 857, "LSVD + cache"),
        ("v1_publish", 1026, "v1 branch"),
    )
    for key, x, name in columns:
        panel.text(x, 140, name, 16, 650, COLORS[key], "middle")
    labels = (
        "Write return",
        "Guest syncfs only",
        "fsync",
        "fdatasync",
        "O_DSYNC write",
        "O_SYNC write",
        "Close",
        "fsync + syncfs",
    )
    for i, (mode, name) in enumerate(zip(plan.MODES, labels, strict=True)):
        y = 180 + 40 * i
        panel.text(36, y, name, 17, 550)
        for key, x, header in columns:
            row = rows.get((key, mode))
            field = "original_cache_sha256" if header == "LSVD + cache" else "sha256"
            if row is None:
                panel.text(x, y, "—", 17, 550, quiet, "middle")
            else:
                ok = row[field] == checks["new"]
                panel.box(x - 69, y - 21, 138, 28, "#e0f2eb" if ok else "#f5e6d4")
                panel.text(
                    x,
                    y - 1,
                    "New image" if ok else "Prior image",
                    16,
                    650,
                    better if ok else "#895011",
                    "middle",
                )
    panel.rule(486)
    panel.text(36, 522, "Highest resident memory per process  ·  MiB", 20, 700)
    for key, x, name in columns:
        if name == "LSVD + cache":
            continue
        rows = [t for t in data["batch"] if t["engine"] == key] + [data["single"][key]]
        panel.text(x, 565, name, 16, 650, COLORS[key], "middle")
        panel.text(
            x, 607, f"{max(r['mount_peak_kib'] for r in rows) / 1024:.2f}", 22, 700, COLORS[key], "middle"
        )
        if key == "layer":
            panel.text(
                x,
                648,
                f"{max(r['worker_peak_kib'] for r in rows) / 1024:.2f}",
                22,
                700,
                COLORS[key],
                "middle",
            )
    panel.text(36, 607, "Mount process", 17, 550)
    panel.text(36, 648, "Blood helper", 17, 550)
    info(
        panel,
        (
            "A fresh reader checked each 64 MiB image. LSVD was reopened with and without the original cache. Dashes mark untested cases.",
            "A process crash leaves the kernel running. Only the last row combines both barriers. A bare write can remain in memory.",
            "Peak RSS covers persistent processes in the timing runs. Peaks can occur at different times. Short-lived CLI children are excluded.",
        ),
    )
    return panel.finish()


def endpoints(data):
    panel = heading(
        data,
        "When does a write finish?",
        "Cumulative times for 32 matched edits at each size. Each small block shows which path was faster at the same address.",
    )
    for y, width in ((149, 4096), (414, 16384)):
        panel.text(36, y, f"{width // 1024} KiB  ·  median ms", 19, 700)
        for x, name, color in ((366, "v1 journal", prior), (495, "v2 WAL", current), (638, "LSVD", other)):
            label(panel, x, y, name, color=color)
        panel.text(886, y, "Lower time at each address", 17, 650, quiet, "middle")
        for i, field in enumerate(("through_fsync_ns", "total_ns")):
            line = y + 58 + 100 * i
            title = "Write + file fsync" if not i else "Same + guest syncfs"
            panel.text(36, line, title, 18, 550)
            values = {k: report.single(data, k, width, field) for k in ("v1_local", "layer", "lsvd")}
            for x, key in zip((366, 495, 638), values, strict=True):
                value(panel, x, line, median(values[key]), COLORS[key])
            outcomes = [
                current if a < b else other if b < a else quiet
                for a, b in zip(values["layer"], values["lsvd"], strict=True)
            ]
            for j, color in enumerate(outcomes):
                panel.box(677 + j * 13, line - 15, 11, 20, color, 2)
            panel.text(677, line + 33, f"v2 faster   {outcomes.count(current)}/32", 17, 650, current)
            label(
                panel, 1091, line + 33, f"LSVD faster   {outcomes.count(other)}/32", color=other, size=17
            )
        if width == 4096:
            panel.rule(367)
    info(
        panel,
        (
            "Both clocks start at the write. Each row shows cumulative time per edit. The guest barrier covers the entire backing filesystem.",
            "Astra v2 syncs a local log tied to its base file. LSVD also publishes backing objects. The guest can still have dirty kernel pages.",
            "The colored blocks compare matched addresses in order. Timing a local barrier does not establish cross-machine publication.",
        ),
    )
    return panel.finish()


def faults(data):
    checks = data["gates"]["results"]
    layer_veto.validate(checks)
    title = "What if a synced batch disappears?"
    panel = Panel(
        title,
        "First and revised local write logs under damage. With the latest seal still present, "
        "the revised reader and writer reject a missing final batch.",
    )
    panel.text(36, 51, title, 32, 700)
    panel.text(1115, 47, "Astra local layer  ·  Boat", 17, 550, quiet, "end")
    panel.text(
        36,
        82,
        "Two 4 KiB writes to an 8 KiB file. Each sync succeeded. A fresh process opens the result.",
        18,
        500,
        quiet,
    )
    panel.rule(105)
    for y, arm, name, color in (
        (151, "control", "First log", prior),
        (227, "current", "Revised log", current),
    ):
        panel.text(36, y, name, 19, 700, color)
        panel.text(36, y + 26, checks[arm]["format"], 16, 550, quiet)
        panel.box(214, y - 22, 200, 56, "#e8eaf2")
        panel.text(
            314, y + 11, "Header only" if arm == "control" else "Header + seal", 17, 650, color, "middle"
        )
        panel.box(426, y - 22, 210, 56, "#e0f2eb")
        panel.text(531, y + 11, "First batch", 17, 650, better, "middle")
        panel.box(648, y - 22, 210, 56, "#f9e5e7")
        panel.text(753, y + 11, "Last batch lost", 17, 650, slower, "middle")
        stale = checks[arm]["cases"]["missing_batch"]["reader"] == "prior"
        panel.text(
            885,
            y + 11,
            "→   Reads stale data" if stale else "→   Refuses to open",
            19,
            700,
            slower if stale else better,
        )
    panel.rule(291)
    panel.text(36, 337, "New process after damage", 19, 700)
    for key, x, pin in (("control", 531, layer_veto.OLD), ("current", 916, data["revisions"]["baseline"])):
        color = prior if key == "control" else current
        panel.text(x, 337, f"{checks[key]['format']}   ·   {pin[:7]}", 19, 700, color, "middle")
        for offset, mode in zip((-90, 90), layer_veto.MODES, strict=True):
            panel.text(x + offset, 377, mode.title(), 16, 650, quiet, "middle")
    labels = ("Intact", "Whole last batch removed", "Final byte removed", "Same bytes in a new base file")
    for index, (case, label_text) in enumerate(zip(layer_veto.CASES, labels, strict=True)):
        y = 429 + index * 60
        panel.text(36, y, label_text, 18, 550)
        for key, x in (("control", 531), ("current", 916)):
            for offset, mode in zip((-90, 90), layer_veto.MODES, strict=True):
                observed = checks[key]["cases"][case][mode]
                stale = observed == "prior"
                message = {"complete": "Both edits", "prior": "Stale data", "rejected": "Refused"}[
                    observed
                ]
                panel.box(x + offset - 83, y - 27, 166, 38, "#f9e5e7" if stale else "#e0f2eb")
                panel.text(x + offset, y - 2, message, 17, 650, slower if stale else better, "middle")
    info(
        panel,
        (
            "The log keeps the latest seal in its header. Truncating just the tail makes the recorded and computed seals disagree.",
            "A missing log or an older complete copy with its matching seal can still hide lost edits. The seal has no independent witness.",
            "This exercise damages local files after clean shutdown. It cannot establish power-loss safety or recovery from a lost machine.",
        ),
    )
    return panel.finish()


def charts(result):
    yield from (edits, endpoints, batches, recovery)
    if "gates" in result:
        yield faults


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("trace", type=Path)
    cli.add_argument("destination", type=Path)
    args = cli.parse_args()
    result = json.loads(args.trace.read_bytes())
    report.validate(result)
    for chart in charts(result):
        pin = result["revisions"]["baseline"][:7]
        (args.destination / f"lsvd-layer-{pin}-{chart.__name__}.svg").write_text(chart(result))
