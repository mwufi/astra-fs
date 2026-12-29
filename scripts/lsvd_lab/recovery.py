#!/usr/bin/env python3
"""Kill an isolated Astra FUSE server before or after local durability barriers."""

import argparse
import contextlib
import errno
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import driver

DATA = b"w" * 4096


@contextlib.contextmanager
def reopen(origin, root, label):
    import astra_mount

    with contextlib.closing(astra_mount.astra.Gateway(origin, root / "keys/writer.token")) as api:
        state = astra_mount.private_folder(root / label)
        folder = astra_mount.journal_folder(state, api, "main", False)
        with contextlib.closing(astra_mount.FileSystem(api, "main", folder)) as fs:
            yield fs


def crash(source, home, origin, label, flags):
    import astra_mount

    point = home / "mount"
    child = subprocess.Popen([
        sys.executable, __file__, source, "--serve", origin, str(home), label,
    ])
    fd = None
    try:
        deadline = time.monotonic() + 30
        while child.poll() is None and time.monotonic() < deadline:
            if astra_mount.mounted(point):
                break
            time.sleep(.02)
        else:
            raise RuntimeError("probe mount failed")
        fd = os.open(point / "volume", os.O_RDWR | flags)
        if os.pwrite(fd, DATA, 0) != len(DATA) or os.pread(fd, len(DATA), 0) != DATA:
            raise ValueError("dirty bytes not immediately visible")
        if label == "fsync":
            os.fsync(fd)
        if label == "fdatasync":
            os.fdatasync(fd)
        if label == "close":
            os.close(fd)
            fd = None
        child.kill()
        if child.wait(15) != -signal.SIGKILL:
            raise RuntimeError("probe server unexpectedly exited")
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()
        if fd is not None:
            try:
                os.close(fd)
            except OSError as exc:
                if exc.errno not in (errno.EIO, errno.ENOTCONN):
                    raise
        if astra_mount.mounted(point):
            subprocess.run(["fusermount3", "-uz", point], check=True, timeout=10)


def probe(source, home):
    driver.drive("seed", source, home, None)
    (home / "mount").mkdir(mode=0o700)
    results = {}
    with driver.gateway(source, home) as reader:
        original = reader.read(reader.lookup(1, "volume"), 0, len(DATA))
        origin = reader.api.origin
        cases = {
            "write": 0, "fsync": 0, "fdatasync": 0, "dsync": os.O_DSYNC,
            "sync": os.O_SYNC, "close": 0,
        }
        for label, flags in cases.items():
            crash(source, home, origin, label, flags)
            with reopen(origin, home, label) as fs:
                recovered = fs.read(fs.lookup(1, "volume"), 0, len(DATA))
                if fs.pin != reader.pin or reader.api.head("main") != reader.pin:
                    raise ValueError("probe unexpectedly published bytes")
                if recovered not in (original, DATA) or original == DATA:
                    raise ValueError("torn or unexpected data after process crash")
                if recovered != DATA and label != "write":
                    raise ValueError(f"acknowledged {label} did not survive process crash")
                if fs.status()["pending"] != int(recovered == DATA):
                    raise ValueError("recovered state disagrees with pending journal")
                results[label] = recovered == DATA
        module = sys.modules[type(reader).__module__]
        return {
            "adapter": module.__name__, "max_io": getattr(module, "MAX_IO", None),
            "sqlite_synchronous": reader.journal.db.execute("PRAGMA synchronous").fetchone()[0],
            "survived_sigkill": results,
        }


if __name__ == "__main__":
    os.umask(0o077)
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("source", type=Path)
    mode = cli.add_mutually_exclusive_group(required=True)
    mode.add_argument("--output", type=Path)
    mode.add_argument("--serve", nargs=3)
    options = cli.parse_args()
    root = options.source.resolve(strict=True)
    if options.serve:
        sys.path[:0] = [str(root / "scripts"), str(root)]
        import astra_mount

        url, folder, case = options.serve
        with reopen(url, Path(folder), case) as drive:
            astra_mount.serve(astra_mount.Operations(drive), Path(folder) / "mount")
    else:
        with tempfile.TemporaryDirectory(dir="/tmp") as directory:
            report = probe(root, Path(directory))
            options.output.write_text(json.dumps(report, indent=2) + "\n")
