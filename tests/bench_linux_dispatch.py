"""Isolate Linux FUSE dispatch costs against a temporary native package tree.

DRIFT_BIN="$PWD/drift" python3 -IB tests/bench_linux_dispatch.py --files 10000
Use --profile separately to count callbacks and sample their CPU cost.
"""

import argparse
import contextlib
import errno
import io
import json
import os
import stat
import subprocess
import sys
import threading
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from bench_linux_metadata import Mount, live, packages
from test_astra_mount import eventually


def daemon(profile, output, args):
    # A statvfs on the root marks each phase without timing the gateway or
    # using /proc. The regular timing run leaves dispatch uninstrumented.
    markers = live.Operations.statfs
    counts = Counter()
    samples = Counter()

    def marker(ops, path):
        result = markers(ops, path)
        with open(output, "a") as stream:
            print(json.dumps(dict(cpu=time.process_time_ns(), counts=counts, samples=samples)),
                  file=stream)
        counts.clear()
        samples.clear()
        return result

    live.Operations.statfs = marker
    if profile:
        os.environ["FUSE_LIBRARY_NAME"] = "fuse3"
        import mfusepy
        wrapper = mfusepy.FUSE._wrapper

        def counted(self, name, func, *args, **kwargs):
            key = f"{name}/{self.operations.requests.opcode}"
            counts[key] += 1
            if name != "getattr" or counts[key] % 32:
                return wrapper(self, name, func, *args, **kwargs)
            start = time.thread_time_ns()
            try:
                return wrapper(self, name, func, *args, **kwargs)
            finally:
                samples[key] += time.thread_time_ns() - start

        mfusepy.FUSE._wrapper = counted
    return live.main(args)


def mixed(root):
    folder = root / "work/node_modules/@astra-lab/pkg-00000"
    moved = folder.with_name("other")
    stop, ready = threading.Event(), threading.Event()

    def reader():
        seen = Counter()
        while not stop.is_set():
            for directory in (folder, moved):
                try:
                    info = directory.lstat()
                    if not stat.S_ISDIR(info.st_mode):
                        raise AssertionError("wrong directory type")
                    size = (directory / "index.js").lstat().st_size
                    if size not in (4096, 4097):
                        raise AssertionError(size)
                    seen["hit"] += 1
                except FileNotFoundError:
                    seen["miss"] += 1
            ready.set()
        return seen

    original = folder.stat().st_ino
    with ThreadPoolExecutor(1) as pool:
        task = pool.submit(reader)
        try:
            if not ready.wait(10):
                raise AssertionError("reader did not start")
            # Change the pin independently while the old directory is hot.
            with contextlib.closing(live.astra.Gateway(
                    os.environ["ASTRA_URL"], os.environ["ASTRA_TOKEN_FILE"])) as peer:
                change = dict(op="chmod", path=str(folder.relative_to(root)), mode=0o710)
                peer.json("apply", {
                    "branch": "shots", "base": peer.head("shots"),
                    "message": "Change package mode", "ops": [change],
                }, repeat=False)
            eventually(lambda: stat.S_IMODE(folder.stat().st_mode) == 0o710)
            folder.rename(moved)
            if folder.exists() or moved.stat().st_ino != original:
                raise AssertionError("stale rename")
            moved.chmod(0o750)
            if stat.S_IMODE(moved.stat().st_mode) != 0o750:
                raise AssertionError("stale mode")
            with (moved / "index.js").open("ab", buffering=0) as out:
                out.write(b" ")
                if os.fstat(out.fileno()).st_size != 4097:
                    raise AssertionError("stale dirty size")
                os.fsync(out.fileno())
            moved.rename(folder)
            if moved.exists() or (folder / "index.js").stat().st_size != 4097:
                raise AssertionError("stale restored path")
        finally:
            stop.set()
        return task.result()


def client(point, count, repeat, mutate):
    attrs, _, _ = packages(count // 50)
    files = [str(point) + p for p, (kind, _) in attrs.items() if kind == stat.S_IFREG]
    groups = defaultdict(list)
    for path in files:
        parent, _, name = path.rpartition("/")
        groups[parent].append(name)

    def full():
        for path in files:
            if os.lstat(path).st_size != 4096:
                raise AssertionError(path)

    def relative():
        for folder, names in groups.items():
            fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
            try:
                for name in names:
                    if os.stat(name, dir_fd=fd, follow_symlinks=False).st_size != 4096:
                        raise AssertionError(name)
            finally:
                os.close(fd)

    def opened():
        with open(files[0], "rb", buffering=0) as stream:
            fd = stream.fileno()
            for _ in files:
                if os.fstat(fd).st_size != 4096:
                    raise AssertionError("bad open-file stat")

    def errors():
        for path in files[::50]:
            for suffix, code in ((".missing", errno.ENOENT), ("/child", errno.ENOTDIR)):
                try:
                    os.lstat(path + suffix)
                except OSError as exc:
                    if exc.errno != code:
                        raise
                else:
                    raise AssertionError(path)
        return {"expected_errors": 2 * len(files[::50])}

    rows = []
    os.statvfs(point)
    for i in range(repeat):
        for fn in (full, relative, opened, errors):
            cpu, start = time.process_time_ns(), time.perf_counter_ns()
            details = fn()
            rows.append(dict(task=fn.__name__, trial=i, ms=(time.perf_counter_ns() - start) / 1e6,
                             cpu_ms=(time.process_time_ns() - cpu) / 1e6, **(details or {})))
            os.statvfs(point)
    if mutate:
        start = time.perf_counter_ns()
        seen = mixed(point)
        rows.append(dict(task="mixed", ms=(time.perf_counter_ns() - start) / 1e6, **seen))
        os.statvfs(point)
    print(json.dumps(rows))


def run(args):
    lab = Mount()
    with contextlib.ExitStack() as stack:
        stack.callback(lab.doCleanups)
        lab.setUp()
        root, source = lab.root, lab.root / "fixture"
        packages(args.files // 50, source)
        subprocess.run([os.environ["DRIFT_BIN"], "--store", root / "objects", "push", source,
                        "-b", "shots", "--base", lab.lab.main], check=True, stdout=subprocess.DEVNULL)
        before = lab.lab.api.head("shots")
        output = root / "markers"
        popen = subprocess.Popen

        def launch(cmd, *a, **kw):
            if isinstance(cmd, list) and len(cmd) > 2 and cmd[2] == live.ROOT / "scripts/astra_mount.py":
                cmd = [*cmd[:2], __file__, "daemon", str(int(args.profile)), output, *cmd[3:]]
            return popen(cmd, *a, **kw)

        mount = stack.enter_context(contextlib.ExitStack())
        with patch.object(subprocess, "Popen", launch):
            point = mount.enter_context(lab.kernel(readonly=args.read_only))
        result = subprocess.check_output(
            [sys.executable, "-IB", __file__, "client", point, str(args.files),
            str(args.repeat), str(int(args.mixed))], env=lab.env, timeout=240)
        rows = json.loads(result)
        marks = [json.loads(line) for line in output.read_text().splitlines()]
        if len(marks) != len(rows) + 1:
            raise AssertionError("unexpected statfs markers")
        for i, row in enumerate(rows):
            mark = marks[i + 1]
            row["daemon_ms"] = (mark["cpu"] - marks[i]["cpu"]) / 1e6
            if args.profile:
                row["calls"] = mark["counts"]
                row["sample_us"] = {k: round(v / (mark["counts"][k] // 32) / 1000, 2)
                                    for k, v in mark["samples"].items()}
            print(json.dumps(row), flush=True)
        mount.close()
        tree = lab.lab.api.tree("shots")
        if (tree["commit"] != before) != args.mixed:
            raise AssertionError("unexpected pin after unmount")
        if args.mixed:
            entries = {row["path"]: row for row in tree["entries"]}
            prefix = "work/node_modules/@astra-lab/pkg-00000"
            path = prefix + "/index.js"
            if (entries[prefix]["mode"] & 0o777 != 0o750
                    or entries[path]["size"] != 4097
                    or "work/node_modules/@astra-lab/other" in entries):
                raise AssertionError("published tree mismatch")
            data = io.BytesIO()
            lab.lab.api.read(tree["commit"], path, data, 4097)
            if data.getvalue() != (source / path).read_bytes() + b" ":
                raise AssertionError("published bytes mismatch")
        print(json.dumps(dict(files=args.files, verified_pin=True, mixed=args.mixed,
                              read_only=args.read_only)))


if __name__ == "__main__":
    if sys.argv[1:2] == ["daemon"]:
        sys.exit(daemon(int(sys.argv[2]), sys.argv[3], sys.argv[4:]))
    if sys.argv[1:2] == ["client"]:
        client(Path(sys.argv[2]), *map(int, sys.argv[3:]))
    else:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("--files", type=int, choices=(1000, 10000), default=10000)
        parser.add_argument("--repeat", type=int, default=1)
        parser.add_argument("--profile", action="store_true")
        mode = parser.add_mutually_exclusive_group()
        mode.add_argument("--mixed", action="store_true", help="race stats with edits and verify publication")
        mode.add_argument("--read-only", action="store_true", help="compare the viewer without custom I/O")
        args = parser.parse_args()
        if not os.getenv("DRIFT_BIN") or args.repeat < 1:
            parser.error("set DRIFT_BIN and use a positive repeat count")
        run(args)
