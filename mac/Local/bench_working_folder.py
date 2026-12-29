"""Time ordinary file operations while the Mac's real folder helper runs.

DRIFT_BIN=/path/to/drift python3 -IB mac/Local/bench_working_folder.py [--mount]
Uses generated files, loopback and Moto. Add --desktop-stall to keep a real
Swift desktop sync session open while holding a publication at the store.
"""

import argparse
import contextlib
import hashlib
import io
import json
import math
import os
from pathlib import Path
import queue
import select
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / "Drive")]
from bench_media_reads import MIB, mounted_path, synthetic
import offline


def check(ok, detail):
    if not ok:
        raise AssertionError(detail)


def digest(name, length):
    return hashlib.shake_256(name.encode()).digest(length)


def ms(start):
    return round((time.monotonic_ns() - start) / 1e6, 4)


def fixture(count, size):
    files = {f"input-{i:04d}.txt": digest(str(i), size) for i in range(count)}
    files["camera.bin"] = digest("camera", 8 * MIB)
    files["edit.txt"] = b"A" * 4096
    files["large.bin"] = digest("large", 32 * MIB + 1)
    return files


def read(folder, sources):
    # Validate the contents outside the timer. Both APFS arms execute the same syscalls.
    start = time.monotonic_ns()
    entries = sorted(p.name for p in os.scandir(folder) if p.name.startswith("input-"))
    sizes = [os.stat(folder / path).st_size for path in entries]
    metadata = ms(start)
    check(len(entries) == len(sources) - 3 and set(sizes) == {len(sources["input-0000.txt"])}, "directory contents changed")
    start = time.monotonic_ns()
    bodies = [(folder / name).read_bytes() for name in entries]
    opens = ms(start)
    check(all(data == sources[name] for name, data in zip(entries, bodies)), "wrong input file")
    media = sources["camera.bin"]
    offsets = [(i * 137 % 2048) * 4096 for i in range(256)]
    with (folder / "camera.bin").open("rb", buffering=0) as file:
        fd = file.fileno()
        start = time.monotonic_ns()
        clips = [os.pread(fd, 4096, pos) for pos in offsets]
        scrub = ms(start)
        check(all(data == media[pos:pos+4096] for data, pos in zip(clips, offsets)), "wrong seek")
        start = time.monotonic_ns()
        blocks = [os.pread(fd, 65536, pos) for pos in range(0, len(media), 65536)]
        scan = ms(start)
        check(b"".join(blocks) == media, "wrong scan")
    return dict(list_stat_ms=metadata, open_read_close_ms=opens, scrub_ms=scrub, scan_ms=scan)


def save(folder, value):
    staged = folder / ".saving"
    start = time.monotonic_ns()
    with staged.open("xb") as file:
        file.write(value)
        file.flush()
        os.fsync(file.fileno())
    os.replace(staged, folder / "edit.txt")
    elapsed = ms(start)
    check((folder / "edit.txt").read_bytes() == value, "failed local save")
    return elapsed


@contextlib.contextmanager
def working(fs, home):
    stop, reports = threading.Event(), queue.Queue()
    config = dict(origin=fs.api.origin, token=fs.api.token, personal=True,
                  branch="main", subtree="", commit=fs.pin, fileLimit=32 * MIB)

    def helper():
        try:
            offline.run(config, home, stop, os.getppid(), reports.put)
        except Exception as exc:
            reports.put(exc)

    def ready(after=None):
        deadline = time.monotonic() + 100
        while True:
            record = reports.get(timeout=max(0, deadline - time.monotonic()))
            if isinstance(record, Exception):
                raise record
            check(not record["conflicts"], "unexpected conflict")
            check(record["phase"] in {"starting", "syncing", "ready"}, record["phase"])
            if record["phase"] == "ready" and record["commit"] != after:
                check(record["skipped"] == 1, "expected one deferred original")
                return record

    thread = threading.Thread(target=helper)
    thread.start()
    try:
        yield ready
    finally:
        stop.set()
        thread.join(30)
        check(not thread.is_alive(), "sync helper did not exit")


@contextlib.contextmanager
def desktop(fs, home, app):
    env = dict(HOME=str(home), CFFIXED_USER_HOME=str(home), TMPDIR=str(home), LANG="en_US.UTF-8",
               PATH=os.defpath)
    with subprocess.Popen([app, fs.api.origin], env=env, cwd=home, stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, bufsize=0) as process:
        def ready(after=None):
            check(select.select([process.stdout], [], [], 90)[0], "desktop timed out")
            data = process.stdout.readline()
            check(data, "desktop terminated")
            row = json.loads(data)
            check(row["commit"] != after, "unexpected duplicate revision")
            return row

        try:
            process.stdin.write((fs.api.token + "\n").encode())
            process.stdin.close()
            yield ready
        finally:
            (home / "stop-bench").touch()
            try:
                status = process.wait(timeout=20)
                if sys.exc_info()[0] is None:
                    check(status == 0, "desktop exit")
            except subprocess.TimeoutExpired:
                process.kill()
                raise


@contextlib.contextmanager
def stall(work, result):
    """Hold an actual conditional branch write until all paired saves finish."""
    from reference.driftfs.store import S3Store

    entered, release = threading.Event(), threading.Event()
    cas = S3Store.cas

    def held(store, key, expected, data):
        if not entered.is_set() and key == "refs/main":
            entered.set()
            check(release.wait(10), "read workload did not complete during stalled publication")
        return cas(store, key, expected, data)

    with patch.object(S3Store, "cas", held):
        try:
            start = time.monotonic_ns()
            save(work, digest("before-stall", 4096))
            check(entered.wait(12), "missing branch update")
            result["save_to_blocked_publish_ms"] = ms(start)
            start = time.monotonic_ns()
            yield
            result["blocked_ms"] = ms(start)
            check(result["blocked_ms"] < 10000, "publication gate timed out")
        finally:
            release.set()


def run(binary, pairs, count, mount, size=4096, *, desktop_stall=False):
    sources = fixture(count, size)
    with tempfile.TemporaryDirectory(prefix="astra-local-pair-", dir="/private/tmp") as folder:
        home = Path(folder)
        # Match the working path's depth and component lengths on the same volume.
        plain = home / "ordinary!" / "Control" / ("x" * 64) / offline.NAME
        plain.mkdir(mode=0o700, parents=True)
        for name, value in sources.items():
            if name != "large.bin":
                (plain / name).write_bytes(value)
        if desktop_stall:
            import boat_working
            app = boat_working.bundle(home, benchmark=True)
        with synthetic(binary, home, sources, 0) as (fs, trace):
            out = dict(files=count, file_size=size, pairs=pairs, rounds=[])
            if mount:
                with mounted_path(fs) as point:
                    out["drive_first"] = read(point, sources)
                    out["drive_repeat"] = [read(point, sources) for _ in range(3)]
            before = fs.api.json("meter")
            reads = len(trace.events)
            start = time.monotonic_ns()
            session = desktop(fs, home, app) if desktop_stall else working(fs, home)
            with session as ready:
                first = ready()
                out["initial_sync_ms"] = ms(start)
                after = fs.api.json("meter")
                out["initial"] = {k: after.get(k, 0) - before.get(k, 0)
                                  for k in ("small_batches", "small_files", "ranges", "file_bytes")}
                out["initial"]["pack_gets"] = len(trace.events) - reads
                out["initial"]["pack_bytes"] = sum(e[2] for e in trace.events[reads:])
                work = home / ".astra-fs" / "Offline" / first["key"] / offline.NAME
                check(work.stat().st_dev == plain.stat().st_dev, "different local volumes")
                check(not (work / "large.bin").exists(), "large asset was materialized")
                paths = dict(ordinary=plain, synced=work)
                for path in paths.values():
                    read(path, sources)
                value = None
                last_save = None
                with stall(work, out) if desktop_stall else contextlib.nullcontext():
                    for number in range(pairs):
                        order = list(paths) if number % 2 == 0 else list(reversed(paths))
                        result = {}
                        value = digest(f"save-{number}", 4096)
                        for arm in order:
                            result[arm] = metrics = read(paths[arm], sources)
                            metrics["save_ms"] = save(paths[arm], value)
                            if arm == "synced":
                                last_save = time.monotonic_ns()
                        out["rounds"].append(result)
                # Wait for the final edit even if a poll observed an earlier save.
                pin = first["commit"]
                while True:
                    pin = ready(pin)["commit"]
                    payload = io.BytesIO()
                    fs.api.read(pin, "edit.txt", payload, len(value), 0, len(value))
                    if payload.getvalue() == value:
                        break
                out["last_save_to_peer_ms"] = ms(last_save)
                upload = home / "remote.txt"
                upload.write_bytes(digest("peer", 4096))
                args = SimpleNamespace(path="edit.txt", branch="main", source=upload,
                                       base=pin, message="Synthetic remote update")
                with contextlib.redirect_stderr(io.StringIO()):
                    next_pin = offline.astra.push(fs.api, args)
                start = time.monotonic_ns()
                check(ready(pin)["commit"] == next_pin, "wrong synchronized version")
                out["peer_to_folder_ms"] = ms(start)
                check((work / "edit.txt").read_bytes() == upload.read_bytes(), "remote edit failed")
                check(not (work / "large.bin").exists(), "deferred file appeared later")
                out["deferred_bytes"] = len(sources["large.bin"])
                out["verified_directions"] = 2
    out["summary"] = {}
    for metric in out["rounds"][0]["ordinary"]:
        def summary(data):
            return dict(median=statistics.median(data), p95=sorted(data)[math.ceil(len(data) * .95) - 1])
        out["summary"][metric] = {
            key: summary([row[key][metric] for row in out["rounds"]]) for key in paths
        }
    return out


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pairs", type=int, default=24)
    parser.add_argument("--files", type=int, default=512)
    parser.add_argument("--size", type=int, default=4096, help="bytes per small file, up to 16 KiB")
    parser.add_argument("--mount", action="store_true")
    parser.add_argument("--desktop-stall", action="store_true")
    args = parser.parse_args()
    if not sys.platform == "darwin" or not (1 <= args.pairs <= 100 and 1 <= args.files <= 2048):
        parser.error("requires macOS, 1–100 pairs and 1–2048 input files")
    if not 1 <= args.size <= 16 << 10:
        parser.error("small files must be between 1 byte and 16 KiB")
    binary = Path(os.environ["DRIFT_BIN"]).resolve(strict=True)
    print(json.dumps(run(binary, args.pairs, args.files, args.mount, args.size,
                         desktop_stall=args.desktop_stall), indent=2))
