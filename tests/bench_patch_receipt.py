"""Time Drive writes through a real loopback gateway on Linux.

Run python3 -IB tests/bench_patch_receipt.py --bin ./drift --fuse --files 1 10000 --writes 128
on each revision. Store growth is logical bytes, HTTP counts are bodies only.
Seeding, opening the Drive and checking pins and bytes are outside the timings.
Omit --fuse to call the shared Drive directly. Both force publication after each
local fsync, with no background worker or debounce, then sync the backing store.
Copy this script into a baseline checkout and pass --compare /path/to/baseline
to alternate the same writes on independent stores using one native binary.
"""

import argparse
import ctypes
import hashlib
import json
import math
import os
import random
import subprocess
import sys
import tempfile
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from pathlib import Path
from time import perf_counter_ns

sys.path.insert(0, str(Path(__file__).resolve().parent))
from drive_contention import FileSystem, astra, check, service
from reference.driftfs.layout import PACK, Packer
from reference.driftfs.repo import Repo

IMAGE = 64 << 20
BLOCK = 4096


def seed(store, files):
    repo = Repo(store)
    packer = Packer({}, repo.io.put)
    rng = random.Random(137)
    image = bytearray()
    parts = []
    for _ in range(IMAGE // PACK):
        data = rng.randbytes(PACK)
        image.extend(data)
        parts.append(packer.add(data))
    file = dict(kind="file", mode=0o644, mtime=1)
    rows = {"": dict(kind="dir", mode=0o755, mtime=1),
            "image": dict(file, chunks=parts, size=IMAGE)}
    for i in range(files - 1):
        rows[f"other-{i:05}"] = dict(file, size=1024, chunks=[packer.add(rng.randbytes(1024))])
    packer.flush()
    return repo._finish("main", None, None, rows, "seed").id, image


def store_bytes(store):
    return sum(p.stat().st_size for p in store.rglob("*") if p.is_file())


def count_http(api, counts):
    request = api.request

    def counted(method, target, **kwargs):
        response, data = request(method, target, **kwargs)
        counts[target.partition("?")[0]] += 1
        counts["sent_bytes"] += len(kwargs.get("body") or b"")
        counts["received_bytes"] += len(data)
        return response, data

    api.request = counted


def mounted_writes(fs, point, run):
    import astra_mount as live

    ready = threading.Event()

    def writer():
        check(ready.wait(15), "mount failed to start")
        try:
            with (point / "image").open("r+b", buffering=0) as image:
                fd = image.fileno()

                def write(offset, data):
                    check(os.pwrite(fd, data, offset) == BLOCK, "short FUSE write")
                    os.fsync(fd)

                run(write)
        finally:
            subprocess.run(["fusermount3", "-u", point], check=True, timeout=15)

    with (live.mountpoint(point) as validate, closing(live.Operations(fs, ready.set)) as ops,
          ThreadPoolExecutor(max_workers=1) as pool):
        validate()
        task = pool.submit(writer)
        live.serve(ops, point)
        task.result()


def measure(home, binary, files, writes, syncfs, fuse, step):
    store = home / "objects"
    base, image = seed(store, files)
    original = hashlib.sha256(image).digest()
    rng = random.Random(42)
    with ExitStack() as stack:
        url = stack.enter_context(service(home, [], binary))
        token = (home / "keys/agent.token").read_text().strip()
        api = stack.enter_context(closing(astra.Gateway.session(url, token)))
        if fuse:
            import astra_mount as live

        drive = live.FileSystem if fuse else FileSystem
        fs = stack.enter_context(closing(drive(api, "main", home / "journal")))
        ino = fs.lookup(1, "image")
        check(fs.pin == base and len(fs.entries) == files, "bad fixture")
        counts = Counter(tree=0)
        for client in (api, fs.remote):
            count_http(client, counts)
        fd = os.open(store, os.O_RDONLY | os.O_DIRECTORY)
        stack.callback(os.close, fd)
        initial = store_bytes(store)
        pins, times = [base], []

        def direct(offset, data):
            check(fs.write(ino, offset, data) == BLOCK, "short write")
            fs.fsync(ino)

        def run(write):
            syncfs(fd)
            for i in range(writes):
                offset = i * (IMAGE // BLOCK) // writes * BLOCK
                data = rng.randbytes(BLOCK)
                if step:
                    step()
                start = perf_counter_ns()
                write(offset, data)
                check(fs.synchronize(force=True), "no publication")
                syncfs(fd)
                times.append((perf_counter_ns() - start) / 1e6)
                pins.append(fs.pin)
                image[offset:offset + BLOCK] = data
            if step:
                step()

        if fuse:
            mounted_writes(fs, home / "mount", run)
        else:
            run(direct)

        http = dict(counts)
        growth = store_bytes(store) - initial
        meter = api.json("meter")
        check(meter["patches"] == writes and meter["patch_bytes"] == writes * BLOCK,
              "expected one patch per write")
        check(not fs.status()["pending"] and fs.lookup(1, "image") == ino, "unsettled inode")
        repo = Repo(store)
        check(repo.head("main")[0] == fs.pin, "stale Drive pin")
        for before, after in zip(pins, pins[1:]):
            check(repo.snapshot(after).commit["parents"] == [before], "broken CAS chain")
        tree = api.tree(fs.pin)
        check(fs.entries == {row["path"]: row for row in tree["entries"]}, "metadata mismatch")
        check(repo.snapshot(fs.pin).read("image") == image, "incorrect final bytes")
        digest = hashlib.sha256()
        for block in repo.snapshot(base).stream("image"):
            digest.update(block)
        check(digest.digest() == original, "original snapshot changed")
        times.sort()
        path = "direct FUSE pwrite" if fuse else "Drive.write"
        return dict(files=files, writes=writes, image_bytes=IMAGE, write_bytes=BLOCK,
                    barrier=path + " + fsync + synchronize(force=True) + syncfs(store)",
                    latency_ms={f"p{p}": times[math.ceil(writes * p / 100) - 1] for p in (50, 95, 99)},
                    http=http, store_growth_bytes=growth, pack_read_bytes=meter["patch_read_bytes"],
                    pack_write_bytes=meter["patch_write_bytes"])


def compare(args, files):
    # Block both writers before starting and before verification. Never time
    # setup, the coordinator or the other process's syncfs on the same device.
    with ExitStack() as stack:
        clients = []
        for root in (args.compare, Path(__file__).resolve().parents[1]):
            command = [sys.executable, "-IB", "tests/bench_patch_receipt.py", "--step",
                       "--bin", str(args.bin.resolve(strict=True)), "--files", str(files),
                       "--writes", str(args.writes)]
            if args.fuse:
                command.append("--fuse")
            proc = stack.enter_context(subprocess.Popen(
                command, cwd=root, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
            ))
            clients.append(proc)
        for proc in clients:
            check(proc.stdout.readline() == "ready\n", "fixture failed")
        for i in range(args.writes):
            for proc in (clients if i % 2 == 0 else reversed(clients)):
                print("go", file=proc.stdin, flush=True)
                check(proc.stdout.readline() == "ready\n", "write failed")
        for proc in clients:
            print("go", file=proc.stdin, flush=True)
        for tag, proc in zip(("baseline", "candidate"), clients):
            result = json.loads(proc.stdout.readline())
            check(proc.wait() == 0, "verification failed")
            print(json.dumps(dict(result, revision=tag)), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin", type=Path, required=True)
    parser.add_argument("--fuse", action="store_true", help="mount with Astra's Linux FUSE adapter")
    parser.add_argument("--compare", type=Path, help="alternate writes with this baseline checkout")
    parser.add_argument("--step", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--writes", type=int, default=128)
    parser.add_argument("--files", type=int, nargs="+", default=[1, 10000])
    args = parser.parse_args()
    if not 1 <= args.writes <= IMAGE // BLOCK or not all(1 <= n <= 100000 for n in args.files):
        parser.error("expected 1–16384 writes and 1–100000 files")
    if sys.platform != "linux":
        parser.error("requires Linux syncfs")
    if args.fuse and os.geteuid() == 0:
        parser.error("use an ordinary user for FUSE")
    os.environ.pop("DRIFT_CACHE", None)
    flush = ctypes.CDLL(None, use_errno=True).syncfs

    def syncfs(fd):
        if flush(fd) != 0:
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error))

    def step():
        print("ready", flush=True)
        check(sys.stdin.readline() == "go\n", "coordinator disconnected")

    for files in args.files:
        if args.compare:
            compare(args, files)
            continue
        with tempfile.TemporaryDirectory(prefix="astra-receipt-") as home:
            result = measure(Path(home).resolve(), args.bin.resolve(strict=True), files, args.writes,
                             syncfs, args.fuse, step if args.step else None)
            print(json.dumps(result), flush=True)


if __name__ == "__main__":
    main()
