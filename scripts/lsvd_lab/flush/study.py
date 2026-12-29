"""Run from the disposable lab after building both writer variants and LSVD."""

import contextlib
import json
import os
import sys
import tempfile
from pathlib import Path
from statistics import median
from unittest.mock import patch

import layer_guest as lab
import layer_workload as plan
from probes import attach, require

LABELS = ("layer", "lsvd", "layer_probe", "lsvd_probe")


def measure(folder):
    command = lab.command
    homes = {label: folder / str(i) for i, label in enumerate(LABELS)}
    engines = {name: name.split("_")[0] for name in LABELS}
    rows = {name: [] for name in LABELS}
    verified = {name: [] for name in LABELS}
    handles = {}
    source = bytearray(lab.initial())
    orders = plan.orders(2 * plan.SINGLES)
    with contextlib.ExitStack() as stack:
        for label in LABELS:
            engine, home = engines[label], homes[label]
            home.mkdir(mode=0o700)
            if label.endswith("_probe"):
                args = command("serve", engine, home)
                args[2] = lab.HERE / "probes.py"
                with patch.object(lab, "command", return_value=args):
                    stack.enter_context(lab.writer(engine, folder, home))
            else:
                stack.enter_context(lab.writer(engine, folder, home))
            handles[label] = lab.opened(home)
            stack.callback(os.close, handles[label])
        epoch = lab.clock()
        for i, ((offset, body), order) in enumerate(zip(plan.singles(), orders, strict=True)):
            if i % plan.SINGLES == 0:
                lab.guest.syncfs(folder)
            source[offset : offset + len(body)] = body
            for slot, code in enumerate(order):
                name = LABELS[plan.ENGINES.index(code)]
                fd = handles[name]
                row = lab.timed_write(fd, homes[name], [(offset, body)], 0)
                require(os.pread(fd, len(body), offset) == body, "bad readback")
                rows[name].append(dict(index=i, slot=slot, **row))
            if (i + 1) % plan.SINGLES == 0:
                wanted = lab.digest(source)
                for name in LABELS:
                    verified[name].append(lab.checkpoint(engines[name], homes[name], wanted))
    for key in ("lsvd_probe", "layer_probe"):
        home = homes[key]
        attach(rows[key], home / "events.json", home / "native" if key == "layer_probe" else None)
    for entries in rows.values():
        for row in entries:
            row["start_ns"] -= epoch
    return {"rows": rows, "checks": verified}


def report(data):
    image = bytearray(lab.initial())
    checks, done = [], 0
    for index, ((offset, payload), order) in enumerate(
        zip(plan.singles(), plan.orders(2 * plan.SINGLES), strict=True)
    ):
        image[offset : offset + len(payload)] = payload
        if (index + 1) % plan.SINGLES == 0:
            checks.append(lab.digest(image))
        for slot, label in enumerate(order):
            key = LABELS[plan.ENGINES.index(label)]
            row = data["rows"][key][index]
            require(
                (row["index"], row["slot"], row["offset"], row["block_bytes"])
                == (index, slot, offset, len(payload)),
                "unexpected ordering",
            )
            require(row["start_ns"] >= done, "overlap")
            done = row["start_ns"] + row["total_ns"]
            through = row["ack_ns"] + row["flush_ns"]
            require(through + row["syncfs_ns"] == row["total_ns"], "bad endpoint")
            if key.startswith("layer"):
                require(row["object_growth"] == len(payload) + 144, "wrong WAL growth")
            if key.endswith("_probe"):
                parts = row["components"]
                require(sum(parts.values()) == through and min(parts.values()) >= 0, "double-counted")
    require(
        all(data["checks"][key] == checks and len(data["rows"][key]) == index + 1 for key in LABELS),
        "image mismatch",
    )
    for width in (4096, 16384):
        for key in LABELS:
            cohort = [r for r in data["rows"][key] if r["block_bytes"] == width]
            spans = [r["ack_ns"] + r["flush_ns"] for r in cohort]
            print(
                width,
                key,
                "median us through fsync",
                round(median(spans) / 1000, 2),
                "through syncfs",
                round(median(r["total_ns"] for r in cohort) / 1000, 2),
            )
            if key.endswith("_probe"):
                for part in cohort[0]["components"]:
                    values = [r["components"][part] for r in cohort]
                    print(
                        " ",
                        part,
                        round(median(values) / 1000, 2),
                        "us",
                        round(100 * median(v / t for v, t in zip(values, spans)), 2),
                        "% median share",
                    )


if __name__ == "__main__":
    os.umask(0o077)
    if sys.argv[1:] == ["--measure"]:
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            root = Path(tmp)
            lab.seed(root)
            result = measure(root)
        report(result)
        with Path("study.json").open("x") as out:
            json.dump(result, out)
    else:
        report(json.loads(Path(sys.argv[1]).read_bytes()))
