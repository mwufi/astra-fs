"""Measure a cold native checkout through the real desktop socket without credentials.

Run one checkout per subprocess to keep child and helper peak RSS independent.
Only pack reads pay the synthetic delay. A nonzero link rate is shared by all
connections. wall_ms covers the native process including its verification.
Fixture setup, checking output files and normal helper teardown are excluded.

Window 1 leaves checkout unconfigured. Window 2 opts in after the private
transport is established. The SDK never predicts or reorders requests.
Linux child RSS can include the pre-exec launcher high-water mark.
"""

import argparse
import hashlib
import io
import json
import os
import re
import resource
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "mac/Local")]
import r2_native
from reference.driftfs.cache import digest
from reference.driftfs.layout import FRAME, key
from reference.driftfs.repo import Repo
from reference.driftfs.store import LocalStore, S3Store

MIB = 1 << 20
BUCKET, PREFIX = "restore-test", "private"
URI = f"s3://{BUCKET}/{PREFIX}"


def fixture(root, packs, size):
    repo = Repo(root / "store", workers=1)
    empty = root / "empty"
    empty.mkdir()
    base = repo.push("main", empty)
    header, parts = [], []
    for i in range(packs):
        data = hashlib.shake_256(str(i).encode()).digest(size)
        pack = digest(data)
        repo.io.put(key("packs", pack), data)
        offset = 0
        if i < 2:
            # Fixed v1 layout even above the packer's 4 MiB grouping target.
            header.append([digest(data[:4096]), 4096, pack, 0, size, []])
            offset = 4096
        frames = [digest(data[j : j + FRAME]) for j in range(offset, size, FRAME)]
        parts.append([digest(data[offset:]), size - offset, pack, offset, size, frames])

    def file(chunks):
        return dict(kind="file", mode=0o600, mtime=0, size=sum(c[1] for c in chunks), chunks=chunks)

    entries = dict(base.entries, header=file(header), video=file(parts))
    pin = repo.publish("main", base.id, entries, {}).id
    names = [key("packs", loc[2]) for loc in parts]
    (root / "fixture").write_text(json.dumps([pin, names, entries]))


class Origin:
    """Delay only real pack GETs. Keep fixture payloads on disk until requested."""

    def __init__(self, root, args, names):
        self.source = LocalStore(root / "store")
        self.args = args
        self.names = names
        self.lock = threading.Lock()
        self.started = threading.Event()
        self.release = threading.Event()
        self.active = self.peak = self.available = 0
        self.calls = []
        self.served = []
        self.received = 0

    def get_object(self, *, Bucket, Key, Range=None):
        if Bucket != BUCKET or not Key.startswith(PREFIX + "/"):
            raise ValueError("wrong workspace")
        name = Key[len(PREFIX) + 1 :]
        offset = 0
        length = None
        reply = {"ETag": '"fixture"'}
        if Range:
            m = re.fullmatch(r"bytes=(\d+)-(\d+)", Range)
            offset = int(m[1])
            length = int(m[2]) + 1 - offset
            reply["ContentRange"] = f"bytes {m[1]}-{m[2]}/{self.args.size}"
        if name.startswith("packs/"):
            data = self.pack(name, offset, length)
        else:
            data = self.source.get(name, offset, length)
        with self.lock:
            self.served.append((name, len(data)))
        return dict(reply, Body=io.BytesIO(data), ContentLength=len(data))

    def pack(self, name, offset, length):
        with self.lock:
            self.calls.append((name, offset, length or self.args.size))
            self.active += 1
            self.peak = max(self.active, self.peak)
            if self.active == min(self.args.window, self.args.packs):
                self.started.set()
            ready = time.monotonic() + self.args.delay_ms / 1000
            if self.args.link_mib:
                duration = (length or self.args.size) / (self.args.link_mib * MIB)
                self.available = ready = max(ready, self.available) + duration
        try:
            if self.args.case in ("terminate", "disconnect"):
                self.release.wait(10)
            time.sleep(max(0, ready - time.monotonic()))
            data = self.source.get(name, offset, length)
            if name == self.names[1]:
                if self.args.case == "corrupt":
                    data = data[:-1] + bytes([data[-1] ^ 1])
                if self.args.case == "short":
                    data = data[:-1]
                if self.args.case == "timeout":
                    raise TimeoutError("simulated timeout")
            with self.lock:
                self.received += len(data)
            return data
        finally:
            with self.lock:
                self.active -= 1


def verify(dest, entries, selected):
    expected = {"header"} if selected else {"header", "video"}
    if {child.name for child in dest.iterdir()} != expected:
        raise AssertionError("unexpected checkout paths")
    for name in expected:
        with (dest / name).open("rb") as stream:
            for digest, length, *_ in entries[name]["chunks"]:
                if hashlib.sha256(stream.read(length)).hexdigest() != digest:
                    raise AssertionError("incorrect restored content")
            if stream.read(1):
                raise AssertionError("unexpected trailing bytes")


def peak_mib(kind):
    units = MIB if sys.platform == "darwin" else 1024
    return round(resource.getrusage(kind).ru_maxrss / units, 2)


def finish(child, timeout):
    _, stderr = child.communicate(timeout=timeout)
    return stderr, time.monotonic()


def measure(args):
    root = args.root
    pin, names, entries = json.loads((root / "fixture").read_text())
    origin = Origin(root, args, names)
    dest = root / "output"
    selected = args.case == "selected"
    binary = args.baseline if args.window == 1 and args.baseline else args.binary
    cmd = [binary, "--store", URI, "--stats", "checkout", pin, dest]
    if selected:
        cmd += ["--only", "header"]
    cached = args.case in ("cached", "warm")
    with ExitStack() as helper:
        helper.enter_context(r2_native.transport(S3Store(BUCKET, PREFIX, client=origin)))
        env = os.environ.copy()
        if args.window == 2:
            env["DRIFT_CHECKOUT_PREFETCH"] = "2"
        if cached:
            env["DRIFT_CACHE"] = str(root / f"cache-{args.window}")
        start = time.monotonic()
        with subprocess.Popen(cmd, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE) as child:
            try:
                if args.case in ("terminate", "disconnect"):
                    if not origin.started.wait(5):
                        raise AssertionError("did not fill the fetch window")
                if args.case == "disconnect":
                    # Shut down the real helper while all GETs are blocked.
                    # Release the fake SDK only after the client observes EOF.
                    with ThreadPoolExecutor(1) as observer:
                        done = observer.submit(finish, child, 5)
                        done.add_done_callback(lambda _: origin.release.set())
                        helper.close()
                        stderr, end = done.result()
                else:
                    if args.case == "terminate":
                        child.terminate()
                    stderr, end = finish(child, 120)
            finally:
                origin.release.set()
                if child.poll() is None:
                    child.kill()
                    child.wait()
    drain = time.monotonic() - end
    helper_peak = peak_mib(resource.RUSAGE_SELF)
    ok = cached or args.case in ("cold", "selected")
    if ok:
        if child.returncode:
            raise AssertionError(stderr[-256:])
        verify(dest, entries, selected)
        expected = [(name, 0, args.size) for name in names]
        if selected:
            expected = [(name, 0, 4096) for name in names[:2]]
        elif args.case == "warm":
            expected = []
        if sorted(origin.calls) != sorted(expected):
            raise AssertionError("extra or missing pack traffic")
        stats = json.loads(stderr.splitlines()[-1])
        if (stats["gets"], stats["get_bytes"]) != (
            len(origin.served), sum(n for _, n in origin.served)
        ):
            raise AssertionError("native stats and wire traffic differ")
    elif args.case == "terminate":
        if child.returncode != -signal.SIGTERM:
            raise AssertionError("did not terminate during GET")
    else:
        reason = b"S3 transport error" if args.case == "timeout" else b"corrupt object"
        if args.case == "short" and args.window == 2:
            reason = b"invalid pack length"
        if args.case == "disconnect":
            reason = b"incomplete S3 response"
        if child.returncode != 1 or dest.exists() or reason not in stderr:
            raise AssertionError(("wrong failure or missing rollback", stderr[-256:]))
    if origin.peak > (1 if selected or cached else args.window):
        raise AssertionError("exceeded fetch window")
    if not ok and len(origin.calls) > args.window + 1:
        raise AssertionError("unbounded reads past abort")
    return dict(
        binary=binary.name, case=args.case, window=args.window, packs=args.packs, pack_bytes=args.size,
        delay_ms=args.delay_ms, link_mib=args.link_mib,
        wall_ms=round((end - start) * 1000, 2), teardown_ms=round(drain * 1000, 2),
        status=child.returncode, pack_gets=len(origin.calls), pack_received=origin.received,
        requested_bytes=sum(c[2] for c in origin.calls), peak_gets=origin.peak,
        output_exists=dest.exists(), native_peak_mib=peak_mib(resource.RUSAGE_CHILDREN),
        helper_peak_mib=helper_peak,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=lambda value: Path(value).resolve(strict=True))
    parser.add_argument("--baseline", type=lambda value: Path(value).resolve(strict=True))
    parser.add_argument("--packs", type=int, default=12)
    parser.add_argument("--pack-mib", type=int, default=4)
    parser.add_argument("--delay-ms", type=int, default=50)
    parser.add_argument("--link-mib", type=int, default=0)
    parser.add_argument("--rounds", type=int, default=1)
    parser.add_argument("--window", type=int, help=argparse.SUPPRESS)
    parser.add_argument("--root", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--case", default="cold", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if (
        args.packs < 2 or not 1 <= args.pack_mib <= 16 or args.rounds < 1
        or min(args.delay_ms, args.link_mib) < 0
    ):
        parser.error("expected at least two packs of 1–16 MiB and nonnegative delay and rate")
    args.size = args.pack_mib * MIB
    if args.root:
        print(json.dumps(measure(args)), flush=True)
        return
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve(strict=True)
        fixture(root, args.packs, args.size)
        run = [sys.executable, "-IB", __file__, *sys.argv[1:], "--root", str(root)]
        cases = ["cold"] * args.rounds + [
            "selected", "cached", "warm", "corrupt", "short", "timeout", "disconnect", "terminate"
        ]
        for i, case in enumerate(cases):
            for window in ((1, 2) if i % 2 == 0 else (2, 1)):
                subprocess.run([*run, "--case", case, "--window", str(window)], check=True)
                if (root / "output").exists():
                    shutil.rmtree(root / "output")


if __name__ == "__main__":
    main()
