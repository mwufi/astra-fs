"""Compare one-shot CLI calls with a local single-client Blood patch worker."""

import argparse
import contextlib
import itertools
import json
import math
import select
import statistics
import struct
import subprocess
import sys
import tempfile
import time
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.lsvd_lab import workload

HEAD = b"H1 " + b"0" * 64 + b"\n"
TIMEOUT = 60
ENV = {"PATH": "/usr/bin:/bin", "LANG": "C", "HOME": ".", "TMPDIR": "."}
ORDER = tuple(itertools.permutations(("cli", "new", "live")))


def check(ok, detail):
    if not ok:
        raise RuntimeError(detail)


def patch(base):
    return b"P1 " + base + b"\n"


def manifest(root, size, offset, data):
    (root / "manifest").write_bytes(
        b"PATCH/1\n" + struct.pack("<5Q", size, size, 1, offset, len(data)) + data
    )


def run(root, command, *args, request=b"", status=0):
    p = subprocess.run([*command, *args], input=request, capture_output=True, cwd=root,
                       env=ENV, timeout=TIMEOUT)
    check(p.returncode == status, (args, p.returncode, p.stderr))
    return p.stdout


@contextlib.contextmanager
def child(root, command):
    p = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         bufsize=0, env=ENV, cwd=root)
    try:
        yield p
        p.stdin.close()
        # Wait for EOF before wait(timeout), whose polling delay would
        # otherwise add about 1 ms to short-lived worker calls.
        check(select.select([p.stdout], [], [], TIMEOUT)[0] and not p.stdout.read(1),
              "missing EOF or unexpected reply")
        check(p.wait(timeout=TIMEOUT) == 0, "child failed")
    finally:
        if p.poll() is None:
            p.kill()
            p.wait()
        p.stdin.close()
        p.stdout.close()


def receive(p, size):
    end = time.monotonic() + TIMEOUT
    data = bytearray()
    while len(data) < size:
        remaining = end - time.monotonic()
        if remaining <= 0 or not select.select([p.stdout], [], [], remaining)[0]:
            raise TimeoutError("child reply")
        part = p.stdout.read(size - len(data))
        check(part, "truncated reply")
        data.extend(part)
    return bytes(data)


def exchange(p, request):
    check(p.stdin.write(request) == len(request), "short request")
    size, = struct.unpack("<Q", receive(p, 8))
    check(0 < size <= 512, "invalid reply length")
    return receive(p, size)


def seed(root, cli, source):
    root.mkdir(mode=0o700)
    return run(root, cli, "push", source).strip()


def preflight(root, cli, worker):
    source = root / "small"
    source.mkdir()
    image = b"x" * 8192
    (source / "image").write_bytes(image)
    d = root / "checks"
    base = seed(d, cli, source)
    valid = patch(base)
    manifest(d, len(image), 0, b"a")
    check(run(d, worker, request=HEAD * 2) == (struct.pack("<Q", 64) + base) * 2,
          "coalesced frames")
    for bad in (valid[:-1], b"X" + valid[1:], patch(b"G" * 64), patch(b"\xff" * 64),
                valid[:-1] + b"!", b"H" + valid[1:]):
        tail = valid if len(bad) == 68 else b""
        check(not run(d, worker, request=bad + tail, status=2), "bad frame accepted")

    path = d / "manifest"
    path.rename(d / "payload")
    path.symlink_to("payload")
    run(d, worker, request=valid, status=1)
    path.unlink()
    with path.open("wb") as out:
        out.truncate(5 << 20)
    run(d, worker, request=valid, status=1)
    check(run(d, cli, "head", "main").strip() == base, "rejected command published")

    with child(d, worker) as w, child(d, [*cli, "serve", "main"]) as reader:
        magic, pin, size = struct.unpack("<8s64sQ", receive(reader, 80))
        check((magic, pin) == (b"DRIFT/1\n", base) and size < 4096, "wrong reader pin")
        row = list(json.loads(receive(reader, size))).index("image")
        path.write_bytes(b"PATCH/1\n")
        check(exchange(w, valid) == b"INVALID", "invalid manifest")
        manifest(d, len(image), 0, b"a")
        pack, = (d / "store" / "packs").glob("*/*")
        original = pack.read_bytes()
        pack.write_bytes(b"!" + original[1:])
        check(exchange(w, valid) == b"INVALID", "corrupt parent accepted")
        pack.write_bytes(original)
        check(exchange(w, HEAD) == base, "failed patch changed head")
        first = json.loads(run(d, cli, "patch", "--base", base, "image", "manifest"))["commit"].encode()
        check(exchange(w, HEAD) == first, "external publication missed")
        check(exchange(w, valid) == b"CONFLICT", "stale base accepted")
        manifest(d, len(image), 1, b"b")
        second = json.loads(exchange(w, patch(first)))["commit"].encode()
        check(exchange(w, HEAD) == second, "worker missed its own publication")
        check(run(d, cli, "cat", "main", "image") == b"ab" + image[2:], "fresh read")
        check(exchange(reader, struct.pack("<3Q", row, 0, 2)) == b"xx", "reader pin drifted")

    # Drop the reply pipe before giving the worker a valid update. A lost
    # acknowledgement can follow a completed CAS. Reconcile before retrying.
    manifest(d, len(image), 2, b"c")
    with subprocess.Popen(worker, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          cwd=d, env=ENV) as lost:
        lost.stdout.close()
        lost.stdin.write(patch(second))
        lost.stdin.close()
        try:
            check(lost.wait(timeout=TIMEOUT) == 1, "missing pipe failure")
        finally:
            if lost.poll() is None:
                lost.kill()
    check(run(d, cli, "cat", "main", "image") == b"abc" + image[3:], "lost publication")
    with child(d, worker) as w:
        check(exchange(w, patch(second)) == b"CONFLICT", "blind retry accepted")


def elapsed(start):
    return (time.perf_counter_ns() - start) / 1e6


def lookups(d, cli, worker, pin, samples):
    with child(d, worker) as w:
        check(exchange(w, HEAD) == pin, "warmup")
        for i in range(32):
            for mode in ORDER[i % len(ORDER)]:
                start = time.perf_counter_ns()
                if mode == "cli":
                    value = run(d, cli, "head", "main").strip()
                elif mode == "new":
                    with child(d, worker) as fresh:
                        value = exchange(fresh, HEAD)
                else:
                    value = exchange(w, HEAD)
                samples["head_" + mode].append(elapsed(start))
                check(value == pin, "head changed")


def trial(root, cli, worker, n, samples):
    source = root / "source"
    source.mkdir()
    image = workload.initial()
    (source / "image").write_bytes(image)
    modes = ORDER[0]
    bases = {m: seed(root / m, cli, source) for m in modes}
    pins = bases.copy()
    expected = bytearray(image)
    edits = next(workload.writes(workload.SEED + n))[2][:32]
    with contextlib.ExitStack() as live:
        for i, (offset, data) in enumerate(edits):
            expected[offset:offset + len(data)] = data
            costs = []
            for mode in ORDER[(i + n) % len(ORDER)]:
                d = root / mode
                manifest(d, len(image), offset, data)
                start = time.perf_counter_ns()
                if mode == "cli":
                    raw = run(d, cli, "patch", "--base", pins[mode], "image", "manifest")
                elif mode == "new":
                    with child(d, worker) as fresh:
                        raw = exchange(fresh, patch(pins[mode]))
                else:
                    if i == 0:
                        w = live.enter_context(child(d, worker))
                    raw = exchange(w, patch(pins[mode]))
                    if i == len(edits) - 1:
                        live.close()
                result = json.loads(raw)
                pins[mode] = result.pop("commit").encode()
                ms = elapsed(start)
                samples["patch_" + mode].append(ms)
                if i == 0:
                    samples["first_" + mode].append(ms)
                elif i < len(edits) - 1:
                    samples["steady_" + mode].append(ms)
                costs.append(result)
            check(costs[0] == costs[1] == costs[2], "pack I/O differs")
    lookups(root / "cli", cli, worker, pins["cli"], samples)
    for mode in modes:
        d = root / mode
        check(run(d, cli, "head", "main").strip() == pins[mode], "wrong final head")
        history = json.loads(run(d, cli, "verify", "--history", pins[mode]))
        check(history["commits"] == len(edits) + 1, "missing publication")
        for pin, content in ((bases[mode], image), (pins[mode], expected)):
            check(run(d, cli, "cat", pin, "image") == content, "readback failed")


def summary(values):
    ordered = sorted(values)
    result = {f"p{p}": ordered[math.ceil(len(values) * p / 100) - 1] for p in (50, 95, 99)}
    result.update(mean=statistics.mean(values), maximum=max(values))
    return {"count": len(values), **{key: round(value, 4) for key, value in result.items()}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cli", type=Path)
    parser.add_argument("worker", type=Path)
    parser.add_argument("--rounds", type=int, default=6, help="zero runs only the protocol checks")
    args = parser.parse_args()
    if args.rounds < 0:
        parser.error("rounds must be nonnegative")
    cli = [args.cli.resolve(strict=True), "--store", "store"]
    worker = [args.worker.resolve(strict=True), "--private-lab"]
    with tempfile.TemporaryDirectory() as tmp:
        preflight(Path(tmp).resolve(), cli, worker)
    print(json.dumps({"preflight": "passed"}), flush=True)
    samples = defaultdict(list)
    for n in range(args.rounds):
        with tempfile.TemporaryDirectory() as tmp:
            trial(Path(tmp).resolve(), cli, worker, n, samples)
    if samples:
        wins = {m: sum(a < b for a, b in zip(samples["patch_live"], samples["patch_" + m], strict=True))
                for m in ("cli", "new")}
        print(json.dumps({"live_wins": wins, "ms": {k: summary(v) for k, v in samples.items()}}))


if __name__ == "__main__":
    main()
