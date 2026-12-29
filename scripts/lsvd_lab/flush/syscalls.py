"""Separate trace of one edit. The real worker pauses after each clock for fresh verification."""

import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path

import layer_guest as lab
import layer_workload as plan
from probes import require

CALLS = "close,open,openat,openat2,creat,fcntl,write,pwrite64,pwritev,pwritev2,writev,io_submit,io_getevents,io_uring_enter,fsync,fdatasync,sync,syncfs,sync_file_range,msync"
STAGES = ("WRITE", "FLUSH", "FILE", "GUEST", "SYNCED")


def blockstats(home):
    # Whole virtual disk counts include other guest activity. No host access.
    dev = home.stat().st_dev
    endpoint = Path(f"/sys/dev/block/{os.major(dev)}:{os.minor(dev)}").resolve()
    if (endpoint / "partition").exists():
        endpoint = endpoint.parent
    try:
        counts = [int(n) for n in (endpoint / "stat").read_text().split()]
    except OSError:
        return {}
    return {
        name: counts[pos]
        for name, pos in (("writes", 4), ("sectors", 6), ("flushes", 15))
        if len(counts) > pos
    }


def worker(engine, home, width):
    sys.path.insert(0, str(lab.SOURCE / "scripts"))
    offset, body = next((p, b) for p, b in plan.singles() if len(b) == width)
    with contextlib.ExitStack() as stack:
        if engine == "layer":
            from layer_client import Layer

            client = stack.enter_context(Layer(lab.BINARY, home / "objects"))
            write, flush = lambda: client.write(1, offset, body), client.sync
        else:
            from volume import Volume

            disk = stack.enter_context(
                contextlib.closing(Volume(lab.LIB, home / "objects", home / "cache"))
            )
            write, flush = lambda: disk.write(offset, body), disk.flush

        counts = {}
        lab.guest.syncfs(home)
        for stage in STAGES:
            counts[stage] = blockstats(home)
            os.write(2, b"PROBE_" + stage.encode())
            if stage == "WRITE":
                require(write() == width, "short write")
            elif stage == "FLUSH":
                flush()
            elif stage == "GUEST":
                lab.guest.syncfs(home)
            else:
                os.write(1, stage.encode() + b"\n")
                require(os.read(0, 1) == b"Y", "verification failed")

        (home / "counters").write_text(json.dumps(counts))


def parse(log):
    phase = "SETUP"
    stages = []
    rows = {k: Counter() for k in ("SETUP", *STAGES[:-1])}
    for line in log.splitlines():
        marker = re.search(r'write\(2[^,]*, "PROBE_([A-Z]+)"', line)
        if marker:
            phase = marker[1]
            stages.append(phase)
            if phase == "SYNCED":
                break
            continue
        match = re.match(r"\s*(?:\d+\s+)?([_a-z0-9]+)\(", line)
        if not match:
            continue
        call = match[1]
        path = "object" if "/objects/" in line else "cache" if "/cache/" in line else "other"
        if path == "other" and call in (
            "close",
            "open",
            "openat",
            "openat2",
            "creat",
            "fcntl",
            "write",
            "writev",
        ):
            continue
        flags = sorted(
            set(
                re.findall(
                    r"\b(?:O_(?:DIRECT|D?SYNC|WRONLY|RDWR|CREAT|TRUNC)|RWF_D?SYNC|IOCB_CMD_[A-Z0-9_]+)\b",
                    line,
                )
            )
        )
        rows[phase][" ".join([path, call, *flags])] += 1
    require(tuple(stages) == STAGES, "incomplete trace")
    require(rows["GUEST"]["other syncfs"] == 1, "missing final syncfs")
    return rows


def trace(engine, folder, width, log):
    home = folder / engine[0]
    home.mkdir(mode=0o700)
    shutil.copytree(folder / engine / "objects", home / "objects")
    offset, body = next((p, b) for p, b in plan.singles() if len(b) == width)
    expected = plan.completed(bytearray(lab.initial()), [(offset, body)])
    verified = []
    cmd = [
        "strace",
        "-qq",
        "-f",
        "-yy",
        "-s",
        "48",
        "-o",
        log,
        "-e",
        "trace=" + CALLS,
        sys.executable,
        "-B",
        __file__,
        engine,
        home,
        str(width),
    ]
    with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as process:
        try:
            for stage in ("FILE", "SYNCED"):
                require(process.stdout.readline() == stage.encode() + b"\n", "unexpected worker exit")
                verified.append(lab.checkpoint(engine, home, expected))
                process.stdin.write(b"Y")
                process.stdin.flush()
            require(process.wait(timeout=40) == 0, "unclean traced exit")
        finally:
            if process.poll() is None:
                process.kill()
    rows = parse(log.read_text())
    if engine == "layer":
        require(
            rows["FLUSH"]["object pwrite64"] == 2 and rows["FLUSH"]["object fsync"] == 1,
            "missing stable barrier",
        )
    return {
        "engine": engine,
        "width": width,
        "sha256": verified,
        "calls": rows,
        "counters": json.loads((home / "counters").read_bytes()),
    }


if __name__ == "__main__":
    os.umask(0o077)
    if sys.argv[1:] == ["--measure"]:
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            root = Path(tmp)
            lab.seed(root)
            result = []
            for width in (4096, 16384):
                for engine in ("layer", "lsvd"):
                    print("Tracing", engine, width, flush=True)
                    with tempfile.TemporaryDirectory(dir="/dev/shm") as scratch:
                        result.append(trace(engine, root, width, Path(scratch) / "events"))
                    shutil.rmtree(root / engine[0])
        with Path("calls.json").open("x") as out:
            json.dump(result, out, indent=2)
    else:
        worker(sys.argv[1], Path(sys.argv[2]), int(sys.argv[3]))
