#!/usr/bin/env python3
"""Diagnostic replay in its own process after the uninstrumented FUSE benchmark."""

import argparse
import contextlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from functools import wraps
from pathlib import Path
from time import perf_counter_ns as clock
from unittest.mock import patch

import driver
from workload import SEED, expected, reads, writes


class Timers:
    """Charge each client-thread interval to the innermost active call."""

    def __init__(self):
        self.current = None
        self.elapsed = Counter()
        self.calls = Counter()
        self.start = 0

    def switch(self, label):
        now = clock()
        if self.current is not None:
            self.elapsed[self.current] += now - self.start
        self.start = now
        self.current = label

    @contextlib.contextmanager
    def measure(self, label):
        parent = self.current
        self.calls[label] += 1
        self.switch(label)
        try:
            yield
        finally:
            self.switch(parent)

    def wrap(self, label, fn):
        @wraps(fn)
        def observed(*args, **kwargs):
            with self.measure(label):
                return fn(*args, **kwargs)
        return observed

    def take(self):
        if self.current is not None:
            raise ValueError("measurement still in progress")
        result = {"exclusive_ns": dict(self.elapsed), "calls": dict(self.calls)}
        self.elapsed.clear()
        self.calls.clear()
        return result


class Database:
    """Delegate to the existing SQLite connection, timing transaction exit."""

    def __init__(self, db, timers):
        self.db = db
        self.timers = timers

    def __getattr__(self, name):
        return getattr(self.db, name)

    def __enter__(self):
        return self.db.__enter__()

    def __exit__(self, *args):
        with self.timers.measure("transaction_exit"):
            return self.db.__exit__(*args)


def profile(source, home):
    driver.drive("seed", source, home, None)
    import astra_mount

    timers = Timers()
    report = {}
    with driver.gateway(source, home) as fs, contextlib.ExitStack() as changes:
        changes.enter_context(patch.object(fs.journal, "db", Database(fs.journal.db, timers)))
        for instance, method, label in (
            (fs.api, "request", "client_http"),
            (fs.remote, "request", "publisher_http"),
            (fs.journal, "write", "journal_write"),
            (fs.journal, "advance", "journal_advance"),
        ):
            if not hasattr(instance, method):
                continue  # The sparse journal no longer uses a separate advance.
            original = getattr(instance, method)
            changes.enter_context(patch.object(instance, method, timers.wrap(label, original)))
        ops = astra_mount.Operations(fs)
        handle = ops.open("/volume", os.O_RDWR)
        for name, block, points in reads(SEED):
            with timers.measure("other"):
                for offset in points:
                    if len(ops.read(None, block, offset, handle)) != block:
                        raise ValueError("short read")
            report[name] = timers.take()
        for name, block, commands in writes(SEED):
            with timers.measure("other"):
                for offset, data in commands:
                    if ops.write(None, data, offset, handle) != block:
                        raise ValueError("short write")
            report[name] = timers.take()
            with timers.measure("other"):
                ops.fsync(None, 0, handle)
                if not fs.synchronize(force=True) or fs.status()["pending"]:
                    raise ValueError("publication failed")
            report[name + "_flush"] = timers.take()
        snapshot = home / "snapshot"
        snapshot.mkdir()
        shutil.copytree(home / "objects", snapshot / "objects")
        ops.release(None, handle)
    subprocess.run(
        [sys.executable, driver.__file__, "verify", source, snapshot], timeout=180, check=True
    )
    if (snapshot / "sha256").read_text() != expected(SEED)["hot_4096"]:
        raise ValueError("profiled run returned a different image")
    return report


if __name__ == "__main__":
    os.umask(0o077)
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("source", type=Path)
    cli.add_argument("--output", type=Path, required=True)
    options = cli.parse_args()
    with tempfile.TemporaryDirectory(dir="/tmp") as scratch:
        rows = profile(options.source.resolve(strict=True), Path(scratch))
        options.output.write_text(json.dumps(rows, indent=2) + "\n")
