"""Measure ordinary file reads on a disposable Astra mount backed by a synthetic S3 session.

Run on macOS with DRIFT_BIN set, boto3 and moto installed, and --mount.
No editor, live bucket, external network or desktop session is used.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import math
import os
from pathlib import Path
import statistics
import sys
import tempfile
import threading
import time
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path[:0] = [str(HERE), str(ROOT), str(ROOT / "scripts"), str(HERE.parent / "Local")]
import astra
import local
import nfs
import r2
from filesystem import FileSystem
from reference.driftfs.layout import Packer

MIB = 1 << 20
BUCKET = "astra-editor-synthetic"
PREFIX = "scratch"
FILES = [f"camera-{i}.bin" for i in range(4)]


class Trace:
    """Add latency only to payload reads at the actual S3Store boundary."""

    def __init__(self, read, delay):
        self.read = read
        self.delay = delay
        self.lock = threading.Lock()
        self.events = []

    def __call__(self, key, offset=0, length=None):
        if not key.startswith("packs/"):
            return self.read(key, offset, length)
        begin = time.monotonic()
        time.sleep(self.delay)
        body = self.read(key, offset, length)
        with self.lock:
            self.events.append((begin, time.monotonic(), len(body)))
        return body

    def measure(self, reads):
        start = len(self.events)
        times = []
        wanted = 0
        for read, source, pos, length in reads:
            before = time.monotonic()
            data = read(pos, length)
            times.append((time.monotonic() - before) * 1000)
            if data != source[pos:pos + length] or len(data) != length:
                raise AssertionError("mismatched media bytes")
            wanted += length
        events = self.events[start:]
        return dict(
            application_bytes=wanted, reads=len(times), pack_gets=len(events),
            pack_bytes=sum(row[2] for row in events), total_ms=round(sum(times), 3),
            median_ms=round(statistics.median(times), 3),
            p95_ms=round(sorted(times)[math.ceil(0.95 * len(times)) - 1], 3),
            max_ms=round(max(times), 3),
        )


@contextlib.contextmanager
def synthetic(binary, home, sources, delay):
    """Use the shipping helper, including its private Blood socket. Block SDK network traffic."""
    with contextlib.ExitStack() as stack:
        env = dict(HOME=str(home), TMPDIR=str(home), PATH=os.defpath,
                   AWS_EC2_METADATA_DISABLED="true", AWS_CONFIG_FILE=os.devnull,
                   AWS_SHARED_CREDENTIALS_FILE=os.devnull, BOTO_CONFIG=os.devnull)
        stack.enter_context(patch.dict(os.environ, env, clear=True))
        stack.enter_context(patch.object(tempfile, "tempdir", str(home)))
        import boto3
        from botocore.httpsession import URLLib3Session
        from moto import mock_aws

        stack.enter_context(patch.object(URLLib3Session, "send", side_effect=AssertionError("network")))
        stack.enter_context(mock_aws())
        client = stack.enter_context(contextlib.closing(boto3.client("s3", region_name="us-east-1")))
        client.create_bucket(Bucket=BUCKET)
        config = dict(bucket=BUCKET, prefix=PREFIX, initialize=True, endpoint="https://fixture.invalid")
        profile = home / "profile"
        with patch.object(local, "engine_options", return_value=["--bin", str(binary)]), \
                contextlib.redirect_stdout(io.StringIO()):
            server = stack.enter_context(r2.workspace(
                profile, config, f"s3://{BUCKET}/{PREFIX}", threading.Event()))
        repo = server.origin.repo
        packer = Packer({}, repo.io.put)
        base = repo.snapshot()
        entries = base.entries.copy()
        for name, source in (sources.items() if isinstance(sources, dict) else zip(FILES, sources)):
            chunks = [packer.add(source[i:i + 4 * MIB]) for i in range(0, len(source), 4 * MIB)]
            entries[name] = dict(kind="file", mode=0o600, mtime=0, size=len(source), chunks=chunks)
        packer.flush()
        pin = repo.publish("main", base.id, entries, {}).id
        trace = Trace(repo.io.store.get, delay)
        stack.enter_context(patch.object(repo.io.store, "get", trace))
        thread = threading.Thread(target=server.serve_forever, args=(0.025,))
        thread.start()
        stack.callback(thread.join, 5)
        stack.callback(server.shutdown)
        api = stack.enter_context(contextlib.closing(astra.Gateway(
            f"http://127.0.0.1:{server.server_port}", profile / "access/agent.token")))
        fs = stack.enter_context(contextlib.closing(FileSystem(api, "main", home / "journal")))
        if not fs.writable or fs.pin != pin:
            raise AssertionError("unexpected workspace")
        yield fs, trace


@contextlib.contextmanager
def mounted_path(fs):
    # A failed eject must never turn automatic temporary directory removal
    # into a traversal of a mounted volume.
    root = Path(tempfile.mkdtemp(prefix="astra-editor-drive-", dir="/private/tmp"))
    point = root / "Astra FS"
    point.mkdir(mode=0o700)
    volume = nfs.Volume(fs, writable=True)
    try:
        volume.mount(point)
        yield point
    finally:
        volume.close()
        if nfs._mountinfo(point) is None:
            point.rmdir()
            root.rmdir()


@contextlib.contextmanager
def drive(fs):
    with mounted_path(fs) as point:
        with contextlib.ExitStack() as stack:
            readers = []
            for name in FILES:
                fd = os.open(point / name, os.O_RDONLY)
                stack.callback(os.close, fd)
                readers.append(lambda start, count, fd=fd: os.pread(fd, count, start))
            yield readers


def interleaved_reads(trace, readers, sources):
    # Alternate 64 KiB reads. A runs straight through while B cuts away to
    # 6 MiB for one MiB, then resumes at 2 MiB. Replay the exact same edit.
    step = 64 << 10
    edit = []
    for a, b in enumerate((0, 1, 6, 2)):
        for pos in range(0, MIB, step):
            edit.append((readers[0], sources[0], a * MIB + pos, step))
            edit.append((readers[1], sources[1], b * MIB + pos, step))

    # Stop on the third cold page, just as a new MiB window begins.
    page = 128 << 10
    seek = [(readers[0], sources[0], 5 * MIB - i * page, page) for i in (2, 1, 0)]
    return dict(interleaved=trace.measure(edit), repeat_interleaved=trace.measure(edit),
                stopped_seek=trace.measure(seek))


def trial(binary, delay, mounted, interleaved=False):
    sources = [hashlib.shake_256(name.encode()).digest(8 * MIB) for name in FILES]
    with tempfile.TemporaryDirectory(prefix="astra-editor-", dir="/private/tmp") as temp, \
            synthetic(binary, Path(temp), sources, delay) as (fs, trace), contextlib.ExitStack() as stack:
        def direct(name):
            ino = fs.paths[name]
            return lambda start, count: fs.read(ino, start, count)

        readers = stack.enter_context(drive(fs)) if mounted else list(map(direct, FILES))
        result = dict(open_pack_bytes=sum(e[2] for e in trace.events))
        if interleaved:
            result.update(interleaved_reads(trace, readers, sources))
        else:
            jumps = [(readers[i % 4], sources[i % 4], (4 + i // 4) * MIB + 8192, 4096)
                     for i in range(16)]
            result["cold_jumps"] = trace.measure(jumps)
            result["repeat_jumps"] = trace.measure(jumps[::-1])
            # Separate the scan and the jumps so all contiguous frames start cold.
            scan = [(readers[1], sources[1], i << 16, 1 << 16) for i in range(64)]
            result["scan"] = trace.measure(scan)
            result["repeat_scan"] = trace.measure(scan)
        result["drive_received"] = fs.status()["received"]
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--delay-ms", type=int, default=40)
    parser.add_argument("--trials", type=int, default=1)
    parser.add_argument("--mount", action="store_true")
    parser.add_argument("--interleaved", action="store_true",
                        help="run a two-clip edit, replay and stopped seek instead of the default trace")
    args = parser.parse_args()
    if args.mount and sys.platform != "darwin":
        parser.error("--mount requires macOS")
    if not 0 <= args.delay_ms <= 250 or not 1 <= args.trials <= 12:
        parser.error("use 0..250 milliseconds and 1..12 trials")
    binary = Path(os.environ["DRIFT_BIN"]).resolve(strict=True)
    samples = [trial(binary, args.delay_ms / 1000, args.mount, args.interleaved)
               for _ in range(args.trials)]
    print(json.dumps(dict(mounted=args.mount, simulated_pack_delay_ms=args.delay_ms, samples=samples),
                     indent=2))


if __name__ == "__main__":
    main()
