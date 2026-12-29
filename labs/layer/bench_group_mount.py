"""Compare single-threaded and grouped FUSE mounts in a disposable Linux guest."""

import argparse
import contextlib
import errno
import hashlib
import itertools
import json
import math
import os
import platform
import select
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import threading
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from statistics import median
from time import monotonic_ns as clock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import layer_mount
from layer_client import Layer

BLOCK = 4096
MODES = ("single", "group")
LAYOUTS = ("same", "distinct")
WRITERS = (1, 4, 8)
FAILURES = (errno.EIO, errno.EBADF)
MOUNT = Path(layer_mount.__file__).resolve()


def require(ok, message):
    if not ok:
        raise ValueError(message)


def limits(pairs, rounds):
    require(type(pairs) is int and pairs in (2, 4, 6, 8), "use 2, 4, 6 or 8 pairs")
    require(type(rounds) is int and 4 <= rounds <= 64, "use 4 to 64 rounds")


def schedule(pairs):
    # Reverse each successive traversal and alternate the first mode per case.
    cells = list(itertools.product(WRITERS, LAYOUTS))
    for pair in range(pairs):
        for writers, layout in (cells if not pair % 2 else reversed(cells)):
            reverse = (pair + cells.index((writers, layout))) % 2
            for mode in (reversed(MODES) if reverse else MODES):
                yield pair, writers, layout, mode


def sha(data):
    return hashlib.sha256(data).hexdigest()


def fixture(pair, writers, layout, rounds):
    """One guarded stripe per writer. Sharing changes only file IDs and offsets."""
    stride = (rounds + 2) * BLOCK
    inputs, operations, ids = {}, [], []
    for index in range(writers):
        ident = index + 1 if layout == "distinct" else 1
        ids.append(ident)
        base = inputs.setdefault(ident, bytearray())
        start = len(base)
        base.extend(hashlib.shake_256(f"base/{pair}/{index}".encode()).digest(stride))
        operations.append([
            (start + (step + 1) * BLOCK,
             hashlib.shake_256(f"edit/{pair}/{index}/{step}".encode()).digest(BLOCK))
            for step in range(rounds)
        ])
    images = {i: data.copy() for i, data in inputs.items()}
    for ident, edits in zip(ids, operations, strict=True):
        for offset, body in edits:
            images[ident][offset:offset + BLOCK] = body
    return ids, inputs, operations, images


def seed(root, inputs):
    base = root / "base"
    base.mkdir()
    for ident, data in inputs.items():
        with (base / str(ident)).open("xb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
    for path in (base, root):
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def observe(binary, root, expected):
    # Start an independent native reader before releasing any writer handle.
    checks = []
    with Layer(binary, root, readonly=True) as reader:
        for ident, body in expected.items():
            require(reader.size(ident) == len(body), "wrong observer size")
            data = reader.read(ident, 0, len(body))
            require(data == body, "fresh observer missed an edit")
            checks.append(sha(data))
    return checks


def batches(raw, ids, operations):
    """Reject skipped, repeated, corrupted and cross-round WAL records."""
    require(raw[:8] == b"ALOG/02\n" and len(raw) >= 40, "unexpected WAL")
    expected = {(ident, offset): (step, writer, body)
                for writer, (ident, edits) in enumerate(zip(ids, operations, strict=True))
                for step, (offset, body) in enumerate(edits)}
    pos, prior, order, counts = 40, bytes(32), [], []
    while pos < len(raw):
        require(len(raw) - pos >= 64, "short batch header")
        magic, start, size, n, parent = struct.unpack_from("<8sQQQ32s", raw, pos)
        require((magic, start, parent) == (b"BATCH/1\n", pos, prior), "broken chain")
        require(0 < n <= len(ids) and size == 96 + n * (48 + BLOCK), "wrong batch length")
        end = pos + size
        require(end <= len(raw), "truncated batch")
        prior = hashlib.sha256(raw[pos:end - 32]).digest()
        require(prior == raw[end - 32:end], "bad batch digest")
        at = pos + 64
        current = len(order) // len(ids)
        for _ in range(n):
            ident, width, offset = struct.unpack_from("<IIQ", raw, at)
            edit = expected.pop((ident, offset), None)
            require(width == BLOCK and edit is not None, "unexpected edit")
            step, writer, data = edit
            require(step == current and data == raw[at + 48:at + 48 + width],
                    "wrong round or contents")
            order.append(writer)
            at += 48 + width
        counts.append(n)
        pos = end
    require(not expected and raw[8:40] == prior, "wrong tip or incomplete WAL")
    return counts, order


def check_batches(counts, order, samples):
    """Each batch must fit in WAL order between its writes and their fsync returns."""
    width, rounds = len(samples), len(samples[0])
    require(isinstance(order, list) and len(order) == width * rounds, "missing WAL writers")
    pos = 0
    for n in counts:
        step, column = divmod(pos, width)
        require(type(n) is int and step < rounds and 1 <= n <= width - column, "cross-round batch")
        if column == 0:
            seen, earliest = set(), 0
        members = order[pos:pos + n]
        for writer in members:
            require(type(writer) is int and 0 <= writer < width and writer not in seen,
                    "invalid WAL writer")
            seen.add(writer)
            # A peer can publish this write before pwrite returns to its thread.
            earliest = max(earliest, samples[writer][step][0])
        require(all(earliest < samples[i][step][2] for i in members), "impossible WAL batch timing")
        pos += n
    require(pos == len(order), "missing batch")


def terminate(proc):
    if proc.poll() is None:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)


@contextlib.contextmanager
def mounted(binary, root, ids, mode, fault):
    # Keep the mountpoint out of any tree that TemporaryDirectory removes.
    point = Path(tempfile.mkdtemp(prefix="group-point-")).resolve()
    command = [sys.executable, "-IB", MOUNT, "--bin", binary, "--root", root, "--mountpoint", point]
    if mode == "group":
        command.append("--group-sync")
    try:
        with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              start_new_session=True) as proc:
            # A blocked kernel call cannot be interrupted by a Python thread timeout.
            watchdog = threading.Timer(90, terminate, args=(proc,))
            watchdog.start()
            try:
                require(select.select([proc.stdout], [], [], 30)[0], "mount startup timeout")
                message = json.loads(proc.stdout.readline())
                require(message == dict(ready=True, writable=True, files=len(set(ids)))
                        and layer_mount.mounted(point), "mount did not become ready")
                with contextlib.ExitStack() as stack:
                    def release(fd):
                        try:
                            os.close(fd)
                        except OSError as exc:
                            if not fault or exc.errno not in FAILURES:
                                raise

                    fds = []
                    for ident in ids:
                        path = point / ("volume" if ident == 1 else f"file-{ident}")
                        fd = os.open(path, os.O_RDWR)
                        stack.callback(release, fd)
                        fds.append(fd)
                    require(len({os.fstat(fd).st_ino for fd in fds}) == len(set(ids)), "wrong inode layout")
                    yield fds, os
                subprocess.run(["fusermount3", "-u", point], check=True, timeout=15)
                require(proc.wait(timeout=15) == 0, "mount process failed")
            finally:
                watchdog.cancel()
                watchdog.join()
                terminate(proc)
    finally:
        if layer_mount.mounted(point):
            subprocess.run(["fusermount3", "-uz", point], check=True, timeout=15)
        require(not layer_mount.mounted(point), "mount cleanup failed")
        point.rmdir()


def concurrent(count, function):
    gate = threading.Barrier(count, timeout=30)

    def run(index):
        try:
            return function(index, gate)
        except BaseException:
            gate.abort()
            raise

    with ThreadPoolExecutor(count) as pool:
        return list(pool.map(run, range(count)))


def measure(handles, io, operations):
    begin = clock()

    def writer(i, gate):
        fd = handles[i]
        samples = []
        for offset, block in operations[i]:
            gate.wait()
            start = clock()
            n = io.pwrite(fd, block, offset)
            written = clock()
            require(n == BLOCK, "short mounted write")
            status = io.fsync(fd)
            end = clock()
            require(status is None, "unexpected fsync result")
            samples.append([start - begin, written - begin, end - begin])
        return samples

    return concurrent(len(handles), writer)


def trial(binary, cell, rounds, session=mounted):
    pair, writers, layout, mode = cell
    ids, original, edits, expected = fixture(pair, writers, layout, rounds)
    with tempfile.TemporaryDirectory(prefix="group-store-") as tmp:
        root = Path(tmp).resolve()
        seed(root, original)
        wal = root / "layer.wal"
        with session(binary, root, ids, mode, False) as (handles, io):
            require(wal.read_bytes() == b"ALOG/02\n" + bytes(32), "fixture already dirty")
            samples = measure(handles, io, edits)
            checks = observe(binary, root, expected)
            for fd, changes in zip(handles, edits, strict=True):
                for offset, body in changes:
                    require(io.pread(fd, BLOCK, offset) == body, "wrong mounted readback")
            snapshot = wal.read_bytes()
            counts, order = batches(snapshot, ids, edits)
            check_batches(counts, order, samples)
        require(wal.read_bytes() == snapshot, "close published a late edit")
        for i, data in original.items():
            require((root / "base" / str(i)).read_bytes() == data, "base changed")
    return dict(cell=list(cell), samples=samples, batches=counts, wal_writers=order, observer=checks)


def fault_blocks():
    return [bytes([i]) * BLOCK for i in range(1, 9)]


def fault_probe(binary, mode, layout, session=mounted):
    ids, inputs, ops, published = fixture(0, 8, layout, 1)
    with tempfile.TemporaryDirectory(prefix="group-probe-") as tmp:
        root = Path(tmp).resolve()
        seed(root, inputs)
        marker, staged = root / "layer.init", root / "marker-held"
        wal = root / "layer.wal"
        with session(binary, root, ids, mode, True) as (handles, io):
            # No later write or close can mask a missing first-round barrier.
            samples = measure(handles, io, ops)
            first = observe(binary, root, published)
            old = wal.read_bytes()
            check_batches(*batches(old, ids, ops), samples)
            # Even a clean sync fails without the marker. Prove all replacements
            # are visible together on the mount while the committed WAL is unchanged.
            blocks = fault_blocks()
            targets = [(fd, offset) for fd, ((offset, _),) in zip(handles, ops, strict=True)]
            for (fd, offset), body in zip(targets, blocks, strict=True):
                require(io.pwrite(fd, body, offset) == BLOCK, "error control failed to stage")
            readback = [io.pread(fd, BLOCK, offset) for fd, offset in targets]
            require(readback == blocks, "missing staged replacement")
            require(old == wal.read_bytes(), "unexpected early publication")

            def fail_sync(i, gate):
                gate.wait()
                try:
                    io.fsync(handles[i])
                except OSError as exc:
                    return exc.errno
                raise ValueError("sync claimed success after marker loss")

            marker.rename(staged)
            try:
                errors = concurrent(len(handles), fail_sync)
                require(errno.EIO in errors and set(errors) <= set(FAILURES), "unexpected fsync errors")
            finally:
                staged.rename(marker)
            checks = observe(binary, root, published)
        require(old == wal.read_bytes(), "failed barrier changed WAL")
    return dict(mode=mode, layout=layout, errors=errors, first=first, observer=checks,
                staged=[sha(body) for body in readback])


def distribution(values):
    ordered = sorted(values)
    return dict(median=median(ordered), p95=ordered[math.ceil(0.95 * len(ordered)) - 1])


def metrics(row, rounds):
    pair, count, layout, _ = row["cell"]
    expected = fixture(pair, count, layout, rounds)[3]
    require(row["observer"] == [sha(data) for data in expected.values()], "stale observer")
    require(len(row["samples"]) == count and all(len(w) == rounds for w in row["samples"]),
            "incomplete matrix")
    samples = defaultdict(list)
    last = active = 0
    for group in zip(*row["samples"], strict=True):
        for start, written, end in group:
            require(all(type(x) is int for x in (start, written, end)) and last <= start < written < end,
                    "bad timer or overlapping rounds")
            samples["write"].append(written - start)
            samples["fsync"].append(end - written)
            samples["total"].append(end - start)
        starts, _, ends = zip(*group, strict=True)
        active += max(ends) - min(starts)
        samples["window"].append(max(ends) - min(starts))
        samples["launch"].append(max(starts) - min(starts))
        samples["finish"].append(max(ends) - min(ends))
        last = max(ends)
    check_batches(row["batches"], row.get("wal_writers"), row["samples"])
    typical = [median(end - start for start, _, end in thread) for thread in row["samples"]]
    return dict(samples=samples, active=active, batches=len(row["batches"]),
                imbalance=max(typical) - min(typical))


def validate(data):
    pairs, rounds = data["pairs"], data["rounds"]
    limits(pairs, rounds)
    require(data["block"] == BLOCK and data["schema"] == 1, "unknown workload")
    for result, case in zip(data["faults"], itertools.product(MODES, LAYOUTS), strict=True):
        require((result["mode"], result["layout"]) == case, "missing fault probe")
        errors = result["errors"]
        require(len(errors) == 8 and errno.EIO in errors and set(errors) <= set(FAILURES),
                "missing failed barrier")
        published = fixture(0, 8, result["layout"], 1)[3]
        require(result["first"] == [sha(body) for body in published.values()], "first barrier missing")
        require(result.get("staged") == [sha(body) for body in fault_blocks()], "bad staged replacements")
        require(result["observer"] == result["first"], "failed sync was visible")
    output = defaultdict(list)
    for row, key in zip(data["rows"], schedule(pairs), strict=True):
        require(tuple(row["cell"]) == key, "missing or unbalanced comparison")
        output[key[1:]].append(metrics(row, rounds))
    return output


def summarize(data):
    cases = validate(data)
    stats = []
    for writers, layout in itertools.product(WRITERS, LAYOUTS):
        arms = [cases[writers, layout, mode] for mode in MODES]
        times = [[entry["active"] for entry in arm] for arm in arms]
        diffs = [b - a for a, b in zip(*times, strict=True)]
        rows = {}
        for label, group, elapsed in zip(MODES, arms, times, strict=True):
            series = {name: distribution([n for rec in group for n in rec["samples"][name]])
                      for name in group[0]["samples"]}
            rows[label] = dict(
                **series, batches=median(row["batches"] for row in group),
                active=median(elapsed), calls=writers * data["rounds"],
                imbalance=median(row["imbalance"] for row in group),
            )
        stats.append(dict(writers=writers, layout=layout, modes=rows, paired_ns=diffs))
    return stats


def report(data):
    stats = summarize(data)
    print("Per-call and round latencies in ms, median/p95. Batches and active ms are trial medians.")
    print("Writers layout mode | write | fsync | total | round | launch skew | finish skew | writer gap | batches/calls | active")
    for value in stats:
        for key, row in value["modes"].items():
            fields = []
            for label in ("write", "fsync", "total", "window", "launch", "finish"):
                fields.append(f'{row[label]["median"]/1e6:.3f}/{row[label]["p95"]/1e6:.3f}')
            print(value["writers"], value["layout"], key, "|", " | ".join(fields),
                  f'| {row["imbalance"]/1e6:.3f} | {row["batches"]:g}/{row["calls"]} | {row["active"]/1e6:.3f}')
        diffs = value["paired_ns"]
        print(f"  Paired group minus single {median(diffs)/1e6:+.3f} ms, "
              f"group lower {sum(d < 0 for d in diffs)}/{len(diffs)}")
    print(f'Validated {len(data["rows"])} runs, {len(data["faults"])} error probes and all independent images.')


def programs():
    files = [Path(__file__), MOUNT, MOUNT.with_name("layer_client.py"), MOUNT.with_name("layer_group.py")]
    return {p.name: sha(p.read_bytes()) for p in files}


def verify_artifact(data):
    require(data["system"]["platform"] == "linux", "expected a Linux guest result")
    require(data["scripts"] == programs(), "check out the measured driver and adapter revisions")
    require(len(data["worker"]) == 64 and len(bytes.fromhex(data["worker"])) == 32, "bad worker digest")
    return validate(data)


def collect(binary, pairs, rounds):
    limits(pairs, rounds)
    require(sys.platform == "linux" and os.getuid() != 0 and os.getuid() == os.geteuid(),
            "run as an ordinary user on disposable Linux")
    require(os.environ.get("DRIFT_TEST_FUSE") == "1", "set DRIFT_TEST_FUSE=1 for real mounts")
    require(Path("/dev/fuse").is_char_device() and shutil.which("fusermount3"), "need FUSE 3")
    require(binary.is_file() and os.access(binary, os.X_OK), "need a trusted native layer binary")
    os.environ["FUSE_LIBRARY_NAME"] = "fuse3"
    import mfusepy

    require(mfusepy.fuse_version_major == 3, "need FUSE 3")
    system = dict(platform=sys.platform, kernel=platform.release(), cpu=platform.machine(), cores=os.cpu_count(),
                  python=platform.python_version(),
                  fuse=subprocess.check_output(["fusermount3", "--version"], text=True).strip())
    data = dict(schema=1, pairs=pairs, rounds=rounds, block=BLOCK, system=system,
                worker=sha(binary.read_bytes()), scripts=programs(),
                faults=[], rows=[])
    for mode, layout in itertools.product(MODES, LAYOUTS):
        print("Checking failure", mode, layout, file=sys.stderr, flush=True)
        data["faults"].append(fault_probe(binary, mode, layout))
    for cell in schedule(pairs):
        print("Pair, writers, layout, mode", *cell, file=sys.stderr, flush=True)
        data["rows"].append(trial(binary, cell, rounds))
    return data


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--output", type=Path, help="collect on disposable Linux and create a new JSON file")
    mode.add_argument("--verify", type=Path, help="check and summarize an existing JSON file offline")
    parser.add_argument("--bin", type=Path, default=os.getenv("ASTRA_LAYER_BIN"))
    parser.add_argument("--pairs", type=int, default=4)
    parser.add_argument("--rounds", type=int, default=32)
    args = parser.parse_args()
    if args.verify:
        data = json.loads(args.verify.read_bytes())
        verify_artifact(data)
        report(data)
        return
    if not args.bin or args.output.exists() or not args.output.parent.is_dir():
        parser.error("provide --bin or ASTRA_LAYER_BIN and a fresh output path")
    os.umask(0o077)

    def stop(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    data = collect(args.bin.resolve(strict=True), args.pairs, args.rounds)
    verify_artifact(data)
    with args.output.open("x") as out:
        # One trial per line keeps a replayable artifact readable in diffs.
        header = {k: v for k, v in data.items() if k != "rows"}
        out.write(json.dumps(header, indent=2)[:-2] + ',\n  "rows": [\n')
        out.write(",\n".join("    " + json.dumps(r, separators=(",", ":")) for r in data["rows"]))
        out.write("\n  ]\n}\n")
    report(data)


if __name__ == "__main__":
    main()
