"""Untimed file barrier checks for the three paths. The reader runs before close."""

import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import layer_guest as lab
from matched import ARMS, operations, sync_seed
from probes import require
from stable import Changes
from syscalls import CALLS, blockstats


def edit(width):
    return next((p, b) for _, p, b in operations() if len(b) == width)


def writer(name, home, width):
    sys.path.insert(0, str(lab.SOURCE / "scripts"))
    offset, body = edit(width)
    objects = home / "objects"
    with contextlib.ExitStack() as stack:
        if name == "layer":
            from layer_client import Layer

            client = stack.enter_context(Layer(lab.BINARY, objects))
            require(client.size(1) == lab.SIZE, "unexpected base")
            write, flush = lambda: client.write(1, offset, body), client.sync
        else:
            from volume import Volume

            disk = stack.enter_context(contextlib.closing(Volume(lab.LIB, objects, home / "cache")))
            write, flush = lambda: disk.write(offset, body), disk.flush
            if name == "lsvd_durable":
                changes = stack.enter_context(contextlib.closing(Changes(objects)))

                def flush():
                    return changes.complete(disk.flush)

            sync_seed(home / "cache")
        sync_seed(objects)
        before = blockstats(home)
        os.write(2, b"STABLE_BEGIN")
        require(write() == width, "short write")
        flush()
        os.write(2, b"STABLE_END")
        after = blockstats(home)
        require(before.keys() == after.keys() and "flushes" in before, "missing virtual disk counters")
        os.write(1, json.dumps({k: after[k] - v for k, v in before.items()}).encode() + b"\n")
        require(os.read(0, 1) == b"Y", "reader failed")


def extract(text, name):
    output = []
    active = False
    for line in text.splitlines():
        if '"STABLE_BEGIN"' in line:
            active = True
            continue
        if '"STABLE_END"' in line:
            break
        if not active:
            continue
        m = re.match(r"\s*(?:\d+\s+)?([_a-z0-9]+)\(", line)
        if not m:
            continue
        op = m[1]
        target = "directory" if "/objects>" in line else "object" if "/objects/" in line else "other"
        if (
            op in ("fsync", "fdatasync", "sync", "syncfs", "sync_file_range", "msync")
            or target == "object"
            and op in ("pwrite64", "pwritev", "writev", "pwritev2")
        ):
            output.append([target, op])
    else:
        raise ValueError("incomplete syscall trace")
    expected = {
        "layer": [["object", "pwrite64"]] * 2 + [["object", "fsync"]],
        "lsvd": [["object", "pwritev"]],
        "lsvd_durable": [["object", "pwritev"], ["object", "fsync"], ["directory", "fsync"]],
    }
    require(output == expected[name], "unexpected sequence " + str(output))
    return output


def trace(root, name, width):
    engine = name.split("_")[0]
    home = root / "w"
    home.mkdir(mode=0o700)
    shutil.copytree(root / engine / "objects", home / "objects")
    expected = lab.digest(lab.initial())
    data = bytearray(lab.initial())
    offset, body = edit(width)
    data[offset : offset + width] = body
    with tempfile.TemporaryDirectory(dir="/dev/shm") as path:
        logfile = Path(path) / "trace"
        command = [
            "strace",
            "-f",
            "-qq",
            "-yy",
            "-s",
            "40",
            "-o",
            logfile,
            "-e",
            "trace=" + CALLS,
            sys.executable,
            "-B",
            __file__,
            name,
            home,
            str(width),
        ]
        with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
            try:
                counters = json.loads(proc.stdout.readline())
                checksum = lab.checkpoint(engine, home, lab.digest(data))
                require(checksum != expected, "unchanged fixture")
                proc.stdin.write(b"Y")
                proc.stdin.flush()
                require(proc.wait(45) == 0, "unclean worker")
            finally:
                if proc.poll() is None:
                    proc.kill()
        sequence = extract(logfile.read_text(), name)
    shutil.rmtree(home)
    return {"engine": name, "width": width, "ops": sequence, "delta": counters, "check": checksum}


def fault_gate(home):
    home.mkdir()
    with contextlib.closing(Changes(home)) as changes:
        for n in (1, 2, 3):
            (home / "example").write_bytes(bytes(n))
            if n == 3:
                require(
                    changes.complete(lambda: None)["names"] == ["example"], "duplicate or missing event"
                )
                break
            steps = [OSError("file")] if n == 1 else [None, OSError("directory")]
            with patch.object(os, "fsync", side_effect=steps) as barrier:
                try:
                    changes.complete(lambda: None)
                except OSError:
                    require(barrier.call_count == n, "failure order")
                else:
                    raise RuntimeError("silent failed barrier")
    print("Both object and directory sync errors surfaced", flush=True)


if __name__ == "__main__":
    os.umask(0o077)
    if len(sys.argv) == 1:
        with tempfile.TemporaryDirectory(dir="/tmp") as temp:
            root = Path(temp)
            fault_gate(root / "gate")
            lab.seed(root)
            result = []
            for width in (4096, 16384):
                for name in ARMS:
                    print("Checking", name, width, flush=True)
                    result.append(trace(root, name, width))
        with Path("object_trace.json").open("x") as out:
            json.dump(result, out)
    else:
        writer(sys.argv[1], Path(sys.argv[2]), int(sys.argv[3]))
