"""Run the fixed-length layer and real comparator mounts on one disposable Linux guest."""

import argparse
import contextlib
import errno
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter_ns as clock

import guest
import layer_workload as plan
from workload import COUNT, SEED, SIZE, digest, initial, metrics, reads

HERE = Path(__file__).resolve().parent
SOURCE = (HERE.parent / "baseline").resolve()
LIB = HERE.parent / "lsvd/liblsvd.so"
BINARY = SOURCE / "labs/layer/astra-layer"


def seed(folder):
    for engine in ("v1", "lsvd", "layer"):
        home = folder / engine
        home.mkdir(mode=0o700)
        if engine == "layer":
            base = home / "objects/base"
            base.mkdir(parents=True)
            (base / "1").write_bytes(initial())
        else:
            cmd = [sys.executable, HERE / "driver.py", "seed", SOURCE, home]
            if engine == "lsvd":
                cmd.extend(["--lsvd", LIB])
            subprocess.run(cmd, check=True, timeout=120)


def command(action, engine, home):
    return [sys.executable, "-B", HERE / "layer_driver.py", action, engine, home, SOURCE, LIB]


def mounted(point):
    # ismount() can report false for a disconnected FUSE endpoint after SIGKILL.
    with open("/proc/self/mountinfo", "rb") as stream:
        return any(row.split()[4] == os.fsencode(point) for row in stream)


@contextlib.contextmanager
def writer(engine, folder, home):
    source = "v1" if engine.startswith("v1_") else engine
    shutil.copytree(folder / source / "objects", home / "objects")
    point = home / "mount"
    point.mkdir(mode=0o700)
    proc = subprocess.Popen(command("serve", engine, home), start_new_session=True)
    try:
        deadline = time.monotonic() + 45
        while proc.poll() is None and time.monotonic() < deadline:
            if mounted(point):
                break
            time.sleep(0.025)
        else:
            raise RuntimeError(f"{engine} mount did not start")
        yield proc
        if proc.poll() is None:
            subprocess.run(["fusermount3", "-u", point], check=True, timeout=15)
            if proc.wait(30):
                raise RuntimeError(f"{engine} exited abnormally")
        elif proc.returncode != -signal.SIGKILL:
            raise RuntimeError(f"{engine} died before unmount")
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(15)
        if mounted(point):
            subprocess.run(["fusermount3", "-uz", point], check=True, timeout=15)
        if mounted(point):
            raise RuntimeError("mount still active")


def opened(home, flags=0):
    fd = os.open(home / "mount/volume", os.O_RDWR | flags)
    if os.fstat(fd).st_size != SIZE:
        os.close(fd)
        raise ValueError("wrong image length")
    return fd


def new_reader(engine, home, *, cache=False):
    """Read all bytes in another process before writer close or after abrupt death."""
    # Keep the reader beside the other short, private lab roots. The pinned
    # legacy library does not handle deeply nested cache paths reliably.
    with tempfile.TemporaryDirectory(dir="/tmp") as temp:
        dest = Path(temp)
        if engine == "layer" or cache:
            # The original layer base's identity is part of the log. For the
            # separate LSVD recovery check reopen the actual writer's log.
            dest = home
        else:
            shutil.copytree(home / "objects", dest / "objects")
            if engine == "v1_local":
                # Quiescent journal, no background sync thread. Omit the SHM
                # index so the new SQLite process must rebuild it from disk.
                (dest / "cache").mkdir(mode=0o700)
                for file in ("writes.sqlite", "writes.sqlite-wal"):
                    path = home / "cache" / file
                    if path.exists():
                        shutil.copy2(path, dest / "cache" / file)
        action = "recover-cache" if cache else "verify"
        result = dest / "sha256"
        result.unlink(missing_ok=True)
        subprocess.run(command(action, engine, dest), check=True, timeout=120)
        return result.read_text()


def checkpoint(engine, home, expected):
    actual = new_reader(engine, home)
    if actual != expected:
        raise ValueError(f"{engine} independent image mismatch")
    return actual


def memory(engine, process):
    # Per-process lifetime maxima of the persistent mount and layer helper.
    # Reading them outside timers avoids polling or a competing sampler.
    def peak(pid):
        status = Path(f"/proc/{pid}/status").read_text().splitlines()
        (row,) = [line for line in status if line.startswith("VmHWM:")]
        if row.split()[2] != "kB":
            raise ValueError("unexpected kernel memory units")
        return int(row.split()[1])

    usage = {"mount_peak_kib": peak(process.pid)}
    if engine == "layer":
        children = Path(f"/proc/{process.pid}/task/{process.pid}/children").read_text().split()
        (helper,) = children
        usage["worker_peak_kib"] = peak(int(helper))
    return usage


def storage(home):
    return {key: guest.stored(home / key) for key in ("objects", "cache")}


def close_after_crash(fd):
    try:
        os.close(fd)
    except OSError as exc:
        if exc.errno not in (errno.EIO, errno.ENOTCONN):
            raise


def crash(folder):
    results = []
    offset, data = plan.crash_edit()
    checks = plan.crash_checks()
    for engine, mode in plan.cases():
        print("kill", engine, mode, flush=True)
        with tempfile.TemporaryDirectory(dir=folder) as directory:
            home = Path(directory)
            with writer(engine, folder, home) as proc:
                flags = {"sync": os.O_SYNC, "dsync": os.O_DSYNC}.get(mode, 0)
                fd = opened(home, flags)
                try:
                    guest.syncfs(home)
                    if os.pwrite(fd, data, offset) != len(data) or os.pread(fd, len(data), offset) != data:
                        raise ValueError("dirty bytes unreadable")
                    if mode in ("fsync", "fsync_syncfs"):
                        os.fsync(fd)
                    if mode in ("syncfs_only", "fsync_syncfs"):
                        guest.syncfs(home)
                    if mode == "fdatasync":
                        os.fdatasync(fd)
                    if mode == "close":
                        os.close(fd)
                        fd = None
                    os.killpg(proc.pid, signal.SIGKILL)
                    if proc.wait(15) != -signal.SIGKILL:
                        raise ValueError("mount process survived SIGKILL")
                finally:
                    if fd is not None:
                        close_after_crash(fd)
            row = {"engine": engine, "mode": mode, "sha256": new_reader(engine, home)}
            if engine == "lsvd":
                row["original_cache_sha256"] = new_reader(engine, home, cache=True)
            for name, value in row.items():
                if name.endswith("sha256") and (
                    value not in checks.values() or mode in plan.BARRIERS and value != checks["new"]
                ):
                    raise ValueError(f"{engine} {mode} recovery failed at {name}")
            results.append(row)
            print("new bytes", row["sha256"] == checks["new"], flush=True)
    return results


def timed_write(fd, home, operations, epoch):
    latencies = []
    before = storage(home)
    begin = clock()
    for offset, body in operations:
        start = clock()
        n = os.pwrite(fd, body, offset)
        finish = clock()
        if n != len(body):
            raise ValueError("short mounted write")
        latencies.append(finish - start)
    accepted = clock()
    os.fsync(fd)
    flushed = clock()
    guest.syncfs(home)
    end = clock()
    after = storage(home)
    row = {
        "start_ns": begin - epoch,
        "ack_ns": accepted - begin,
        "flush_ns": flushed - accepted,
        "syncfs_ns": end - flushed,
        "total_ns": end - begin,
        "object_growth": after["objects"] - before["objects"],
        "cache_growth": after["cache"] - before["cache"],
    }
    if len(operations) == COUNT:
        row.update(metrics(latencies, accepted - begin, len(operations[0][1])))
    else:
        row["offset"] = operations[0][0]
        row["block_bytes"] = len(operations[0][1])
    return row


def timed_read(fd, image, points, width, epoch):
    latencies, bodies = [], []
    begin = clock()
    for offset in points:
        start = clock()
        body = os.pread(fd, width, offset)
        latencies.append(clock() - start)
        bodies.append(body)
    end = clock()
    if any(body != image[p : p + width] for p, body in zip(points, bodies, strict=True)):
        raise ValueError("incorrect mounted read")
    return {"start_ns": begin - epoch, **metrics(latencies, end - begin, width)}


def publications(engine, home, writes):
    if engine == "v1_publish":
        rows = json.loads((home / "received.json").read_bytes())
        for item, extra in zip(writes, rows, strict=True):
            item.update(extra)


def single(folder):
    """All mounts stay open, only one request runs at a time."""
    expected = bytearray(initial())
    outputs, handles, procs, homes = {}, {}, {}, {}
    with contextlib.ExitStack() as stack:
        for engine in plan.ENGINES:
            home = folder / ("single-" + engine)
            home.mkdir()
            homes[engine] = home
            procs[engine] = stack.enter_context(writer(engine, folder, home))
            handles[engine] = opened(home)
            stack.callback(os.close, handles[engine])
            outputs[engine] = {"writes": [], "checks": []}
        epoch = clock()
        for i, ((offset, body), order) in enumerate(
            zip(plan.singles(), plan.orders(2 * plan.SINGLES), strict=True)
        ):
            if i % plan.SINGLES == 0:
                guest.syncfs(folder)
            if i % 4 == 0:
                print("single cycle", i // 4 + 1, flush=True)
            expected[offset : offset + len(body)] = body
            for slot, engine in enumerate(order):
                fd = handles[engine]
                row = timed_write(fd, homes[engine], [(offset, body)], epoch)
                if os.pread(fd, len(body), offset) != body:
                    raise ValueError("stale immediate read")
                outputs[engine]["writes"].append({"index": i, "slot": slot, **row})
            if (i + 1) % plan.SINGLES == 0:
                checksum = digest(expected)
                for engine in plan.ENGINES:
                    outputs[engine]["checks"].append(checkpoint(engine, homes[engine], checksum))
        for engine in plan.ENGINES:
            outputs[engine].update(memory(engine, procs[engine]))
    for engine in plan.ENGINES:
        publications(engine, homes[engine], outputs[engine]["writes"])
    return outputs


def batch(folder):
    results = []
    epoch = clock()
    for index, order in enumerate(plan.orders(plan.ROUNDS)):
        current = SEED + index
        for engine in order:
            print("batch", index + 1, engine, flush=True)
            with tempfile.TemporaryDirectory(dir=folder) as temp:
                home = Path(temp)
                checks, jobs = {}, {}
                with writer(engine, folder, home) as proc:
                    image = bytearray(initial())
                    fd = opened(home)
                    try:
                        guest.syncfs(home)
                        for name, width, points in reads(current):
                            jobs[name] = timed_read(fd, image, points, width, epoch)
                        changed, write_rows = [], []
                        for name, width, edits in plan.batches(current):
                            guest.syncfs(home)
                            row = timed_write(fd, home, edits, epoch)
                            write_rows.append(row)
                            jobs[name] = row
                            expected = plan.completed(image, edits)
                            checks[name] = checkpoint(engine, home, expected)
                            if name.startswith("spread_"):
                                changed.append((width, [p for p, _ in edits]))
                        for width, points in changed:
                            jobs[f"edited_{width}"] = timed_read(fd, image, points, width, epoch)
                        rss = memory(engine, proc)
                    finally:
                        os.close(fd)
                publications(engine, home, write_rows)
                results.append({"engine": engine, "seed": current, "checks": checks, "jobs": jobs, **rss})
                print(
                    "ms",
                    {
                        name: round(row.get("total_ns", row["wall_ns"]) / 1e6, 2)
                        for name, row in jobs.items()
                    },
                    flush=True,
                )
    return results


def run(part):
    binaries = {"layer": BINARY, "v1": SOURCE / "drift", "lsvd": LIB}
    result = {
        "system": guest.system(),
        "image_bytes": SIZE,
        "started_utc": datetime.now(timezone.utc).isoformat(),
        "binaries": {key: digest(path.read_bytes()) for key, path in binaries.items()},
    }
    with tempfile.TemporaryDirectory(dir="/tmp") as temp:
        folder = Path(temp)
        seed(folder)
        result[part] = {"crash": crash, "single": single, "batch": batch}[part](folder)
    return result


if __name__ == "__main__":
    os.umask(0o077)
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("part", choices=("crash", "single", "batch"))
    cli.add_argument("output", type=Path)
    args = cli.parse_args()
    args.output.write_text(json.dumps(run(args.part), indent=2) + "\n")
