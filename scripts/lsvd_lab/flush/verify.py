"""Verify both independent readers and each exclusive interval, then print a replayable report."""

import argparse
import hashlib
import json
import sys
from pathlib import Path
from statistics import median

sys.path.insert(0, str(Path(__file__).resolve().parent))
import run
import instrument
from probes import require

HERE = Path(__file__).resolve().parent


def stats(rows, width, keys):
    selected = [row for row in rows if row["block_bytes"] == width]
    times = [sum(row["components"][key] for key in keys) for row in selected]
    shares = [v / (row["ack_ns"] + row["flush_ns"]) for v, row in zip(times, selected, strict=True)]
    return median(times) / 1000, 100 * median(shares)


def validate(data, repo):
    scripts = repo / "scripts/lsvd_lab"
    sys.path.insert(1, str(scripts))
    import study
    import layer_workload as plan
    import layer_veto
    from workload import initial

    require(
        data["pins"] == {"lsvd": "a73bbe5d52f3375104fb2363775f1a81323e7852", "baseline": run.PIN},
        "wrong sources",
    )
    uploaded = set(run.FILES) | {"layer_guest.py", "layer_driver.py", "layer_workload.py"}
    require(set(data["scripts"]) == uploaded, "incomplete programs")
    for name in uploaded:
        path = (HERE if name in run.FILES else scripts) / name
        require(hashlib.sha256(path.read_bytes()).hexdigest() == data["scripts"][name], f"changed {name}")
    layer_veto.validate(data["gates"]["results"])
    require(
        data["gates"]["results"]["current"]["sha256"]
        == data["binaries"]["baseline/labs/layer/astra-layer"],
        "wrong binary",
    )
    require(
        data["gates"]["passed"] == ["native-unit", "native-eio", "strict"]
        and data["checks"]
        == {"test_astra_mount": 13, "test_layer_client": 13, "test_layer_mount": 8, "strict": 18},
        "missing gates",
    )
    require(
        hashlib.sha256((scripts / "layer_veto.py").read_bytes()).hexdigest()
        == data["gates"]["files"]["lsvd_lab/layer_veto.py"],
        "wrong veto code",
    )
    require(set(data["study"]["rows"]) == set(study.LABELS), "wrong study labels")
    require(set(data["study"]["checks"]) == set(study.LABELS), "wrong receipt labels")
    for entries in data["study"]["rows"].values():
        for row in entries:
            require(min(row[k] for k in ("ack_ns", "flush_ns", "syncfs_ns")) > 0, "bad timer")
    study.report(data["study"])
    for engine in ("layer", "lsvd"):
        expected = {"write_dispatch", "write_adapter", "commit_dispatch", "commit_adapter"}
        if engine == "layer":
            expected.update(("write_transport", "commit_transport", *instrument.WRITE, *instrument.SYNC))
        else:
            expected.update(("rbd_write", "rbd_flush"))
        for row in data["study"]["rows"][engine + "_probe"]:
            parts = row["components"]
            require(set(parts) == expected, "missing span")
            on_write = sum(
                v
                for name, v in parts.items()
                if name.startswith("write_") or name in (*instrument.WRITE, "rbd_write")
            )
            require(on_write == row["ack_ns"], "wrong write boundary")
    require(len(data["syscalls"]) == 4, "wrong number of traces")
    for row, case in zip(
        data["syscalls"],
        [(size, key) for size in (4096, 16384) for key in ("layer", "lsvd")],
        strict=True,
    ):
        size, engine = case
        require((row["width"], row["engine"]) == case, "trace order mismatch")
        edit = next(pair for pair in plan.singles() if len(pair[1]) == size)
        require(row["sha256"] == [plan.completed(bytearray(initial()), [edit])] * 2, "wrong fresh reader")
        require(row["calls"]["GUEST"]["other syncfs"] == 1, "missing syncfs")
        if engine == "layer":
            require(
                row["calls"]["FLUSH"].get("object fsync") == 1
                and row["calls"]["FLUSH"].get("object pwrite64") == 2,
                "missing local barrier",
            )
        else:
            both = row["calls"]["WRITE"], row["calls"]["FLUSH"]
            counted = [{k: n for k, n in calls.items() if k != "other io_uring_enter"} for calls in both]
            require(
                counted
                == [
                    {},
                    {"object openat O_CREAT O_RDWR O_TRUNC": 1, "object pwritev": 1, "object close": 1},
                ],
                "stock completion changed",
            )
        last = dict.fromkeys(("writes", "sectors", "flushes"), 0)
        for step in ("WRITE", "FLUSH", "FILE", "GUEST", "SYNCED"):
            counts = row["counters"][step]
            require(
                set(last) == set(counts)
                and all(isinstance(counts[k], int) and counts[k] >= last[k] for k in last),
                "invalid disk counters",
            )
            last = counts
        print(engine, size, "write", row["calls"]["WRITE"], "flush", row["calls"]["FLUSH"])
        print(
            "block counters before -> after",
            row["counters"].get("WRITE"),
            "->",
            row["counters"].get("FILE"),
        )
    print("All independent checks and measured intervals verified.")


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--source", type=Path, required=True)
    cli.add_argument("--evidence", type=Path, default=HERE / "evidence.json")
    args = cli.parse_args()
    validate(json.loads(args.evidence.read_bytes()), args.source.resolve(strict=True))
