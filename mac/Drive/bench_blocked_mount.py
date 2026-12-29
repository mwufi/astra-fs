"""Can an independent warm read or fstat finish during a stalled clean fetch?

Set DRIFT_BIN and install the dependencies of bench_media_reads.py. Default to
concurrent in-process NFS RPCs as a control. Only --mount uses the macOS kernel.
RPC arrival means a worker has read the whole record, excluding any socket queue.
All timestamps are milliseconds relative to the start of the gateway stall.
"""

import argparse
import contextlib
import hashlib
import json
import os
import stat
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from bench_media_reads import FILES, synthetic
import nfs

COLD, WARM, ATTR = FILES[:3]
ROLES = {COLD: "cold", WARM: "warm", ATTR: "attributes"}
COUNT = 4096
PROCS = {1: "GETATTR", 4: "ACCESS", 6: "READ"}


@contextlib.contextmanager
def mounted_jobs(fs, sources):
    # Never put a mount under a recursively cleaned temporary directory.
    root = Path(tempfile.mkdtemp(prefix="astra-blocked-", dir="/private/tmp"))
    point = root / "Astra FS"
    point.mkdir(mode=0o700)
    volume = nfs.Volume(fs, writable=False)
    try:
        volume.mount(point)
        with contextlib.ExitStack() as stack:
            def opened(name):
                fd = os.open(point / name, os.O_RDONLY)
                stack.callback(os.close, fd)
                return fd

            attr_fd = opened(ATTR)

            def attrs():
                info = os.fstat(attr_fd)
                return stat.S_ISREG(info.st_mode), info.st_size, info.st_ino

            expected = attrs()
            if expected[:2] != (True, len(sources[ATTR])):
                raise AssertionError("wrong initial attributes")
            time.sleep(2.05)  # Expire actimeo=1 only on the third file.
            jobs = {name: (partial(os.pread, opened(name), COUNT, 0), sources[name][:COUNT])
                    for name in (COLD, WARM)}
            yield {**jobs, ATTR: (attrs, expected)}
    finally:
        volume.close()
        if nfs._mountinfo(point) is not None:
            raise RuntimeError(f"mount still present at {point}")
        point.rmdir()
        root.rmdir()


def rpc_jobs(fs, sources):
    """Send the same independent operations directly through the protocol lock."""
    rpc = nfs._Protocol(fs, False, None)
    u, opaque = nfs._u, nfs._opaque
    auth = u(0) + opaque(b"local") + u(os.geteuid(), os.getegid(), 0)
    jobs = {}
    for xid, (name, data) in enumerate(sources.items(), 1):
        ino = fs.paths[name]
        proc = 1 if name == ATTR else 6
        call = u(xid, 0, 2, nfs._NFS, 3, proc, 1) + opaque(auth) + u(0, 0) + opaque(rpc.handle(ino))
        reply = u(xid, 1, 0, 0, 0, 0, 0)
        if proc == 6:
            call += nfs._q(0) + u(COUNT)
            reply += rpc._post(ino) + u(COUNT, 0) + opaque(data[:COUNT])
        else:
            reply += rpc._attr(ino, fs.getattr(ino))
        jobs[name] = partial(rpc.request, call), reply
    return contextlib.nullcontext(jobs)


def measure(fs, jobs):
    entered, release, expired = threading.Event(), threading.Event(), threading.Event()
    start = None
    read = type(fs.api).read
    fetches = []

    def gated(api, pin, path, *args):
        nonlocal start
        fetches.append(path)
        if path == COLD and not entered.is_set():
            start = time.monotonic()
            entered.set()
            if not release.wait(3):  # Independent backstop below the NFS RPC timeout.
                expired.set()
                release.set()
        return read(api, pin, path, *args)

    def timed(name):
        operation, expected = jobs[name]
        begin = time.monotonic()
        actual = operation()
        end = time.monotonic()
        if actual != expected:
            raise AssertionError(f"incorrect {ROLES[name]} result")
        return begin, end

    with patch.object(type(fs.api), "read", gated), ThreadPoolExecutor(3) as pool:
        futures = {COLD: pool.submit(timed, COLD)}
        try:
            if not entered.wait(3):
                raise RuntimeError("cold read never reached the gateway")
            for name in (WARM, ATTR):
                futures[name] = pool.submit(timed, name)
            time.sleep(1)
        finally:
            stop = time.monotonic()
            release.set()
        times = {name: task.result(timeout=10) for name, task in futures.items()}
    if expired.is_set() or not (times[COLD][0] <= start < stop <= times[COLD][1]):
        raise RuntimeError("invalid stall window")
    if set(fetches) != {COLD} or any(times[name][0] >= stop for name in (WARM, ATTR)):
        raise RuntimeError("unexpected cache miss or late probe")
    return start, stop, times


def trial(binary, mounted):
    sources = {name: hashlib.shake_256(name.encode()).digest((128 << 10) + i)
               for i, name in enumerate(ROLES)}
    events = []
    worker = threading.local()
    request, dispatch = nfs._Protocol.request, nfs._Protocol._dispatch

    def arrival(protocol, data):
        worker.arrived = time.monotonic()
        return request(protocol, data)

    def observed(protocol, proc, args):
        now = time.monotonic()
        if proc in PROCS:
            cursor = nfs._XDR(args.data)
            cursor.pos = args.pos
            name = names.get(protocol.inode(cursor))
            if name:
                events.append((worker.arrived, now, name, proc, threading.current_thread().name))
        return dispatch(protocol, proc, args)

    with tempfile.TemporaryDirectory(prefix="astra-stall-", dir="/private/tmp" if mounted else None) as tmp, \
            synthetic(binary, Path(tmp), sources.values(), 0) as (fs, _):
        names = {fs.paths[name]: name for name in ROLES}
        # Only FileSystem sees these bytes before the trial. No mounted pread.
        if fs.read(fs.paths[WARM], 0, len(sources[WARM])) != sources[WARM]:
            raise AssertionError("warmup mismatch")
        with patch.object(nfs._Protocol, "request", arrival), \
                patch.object(nfs._Protocol, "_dispatch", observed), \
                (mounted_jobs if mounted else rpc_jobs)(fs, sources) as jobs:
            start, stop, times = measure(fs, jobs)

    def ms(t):
        return round((t - start) * 1000, 3)

    result = dict(mounted=mounted, gate_ms=ms(stop))
    for name, (begin, end) in times.items():
        rows = []
        for arrived, dispatched, path, proc, thread in sorted(events):
            if path != name:
                continue
            if proc == 6 and arrived < begin:
                raise RuntimeError("unexpected NFS READ before the probe")
            if begin <= arrived <= end:
                rows.append(dict(op=PROCS[proc], worker=thread,
                                 arrival_ms=ms(arrived), dispatch_ms=ms(dispatched),
                                 arrived_while_blocked=start <= arrived < stop,
                                 dispatched_while_blocked=start <= dispatched < stop))
        if name != ATTR and not any(row["op"] == "READ" for row in rows):
            raise RuntimeError(f"{ROLES[name]} read had no NFS READ during pread")
        result[ROLES[name]] = dict(
            start_ms=ms(begin), end_ms=ms(end), latency_ms=round((end - begin) * 1000, 3),
            completed_while_blocked=end < stop, rpc=rows,
        )
    result["attributes"]["getattr_observed"] = any(
        row["op"] == "GETATTR" for row in result["attributes"]["rpc"])
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mount", action="store_true")
    args = parser.parse_args()
    if args.mount and sys.platform != "darwin":
        parser.error("--mount requires macOS")
    print(json.dumps(trial(Path(os.environ["DRIFT_BIN"]).resolve(strict=True), args.mount), indent=2))


if __name__ == "__main__":
    main()
