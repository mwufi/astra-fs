"""Time the live Linux metadata path, its callbacks and equivalent local syscalls.

DRIFT_BIN="$PWD/drift" python3 -IB tests/bench_linux_metadata.py --fuse
Uses a disposable loopback gateway. Never drops host caches or reads file bodies.
"""

import argparse
import contextlib
import cProfile
import json
import os
import pstats
import resource
import stat
import subprocess
import sys
import time
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_astra_mount import Mount, live


def packages(count, root=None):
    # Same package shape as native_folder_lab, without npm or registry access.
    dirs = defaultdict(set)
    attrs, links = {}, {}
    for i in range(count):
        name, tool = f"@astra-lab/pkg-{i:05}", f"astra-{i:05}"
        files = {
            "package.json": json.dumps({"name": name, "version": "1.0.0", "main": "index.js",
                                        "bin": {tool: "cli.js"}}),
            "index.js": f"module.exports = {i}\n",
            "cli.js": f"#!/usr/bin/env node\nconsole.log(require('./index')) // {i}\n",
            **{f"src/data-{j}.js": f"module.exports = [{i},{j}]\n" for j in range(47)},
        }
        base = f"/work/node_modules/{name}"
        link = f"/work/node_modules/.bin/{tool}"
        links[link] = f"../{name}/cli.js"
        attrs[link] = stat.S_IFLNK, len(links[link])
        if root:
            (root / (base[1:] + "/src")).mkdir(parents=True)
            (root / link[1:]).parent.mkdir(exist_ok=True)
            (root / link[1:]).symlink_to(links[link])
        for rel, text in files.items():
            path = f"{base}/{rel}"
            attrs[path] = stat.S_IFREG, 4096
            if root:
                (root / path[1:]).write_bytes(text.encode().ljust(4096))
                if rel == "cli.js":
                    (root / path[1:]).chmod(0o755)
    for path in attrs:
        while path:
            path, _, name = path.rpartition("/")
            dirs[path or "/"].add(name)
    return attrs, dirs, links


def emit(**row):
    print(json.dumps(row), flush=True)


@contextlib.contextmanager
def timing(layer, task, iteration):
    cpu, start = time.process_time_ns(), time.perf_counter_ns()
    yield
    wall = time.perf_counter_ns() - start
    emit(layer=layer, task=task, iteration=iteration, wall_ms=wall / 1e6,
         cpu_ms=(time.process_time_ns() - cpu) / 1e6)


def profile(task, function):
    with cProfile.Profile() as profiler:
        function()
    stats = pstats.Stats(profiler).stats
    top = sorted(stats.items(), key=lambda item: item[1][2], reverse=True)[:8]
    emit(profile=task, top_self_ms=[
        [f"{Path(file).name}:{line}:{func}", calls, round(seconds * 1000, 2)]
        for (file, line, func), (_, calls, seconds, *_) in top
    ])


def scan(layer, count, repeat, root="", ops=None):
    attrs, dirs, links = packages(count)

    def lstat():
        for path, expected in attrs.items():
            if ops:
                row = ops.getattr(path)
                actual = stat.S_IFMT(row["st_mode"]), row["st_size"]
            else:
                row = os.lstat(root + path)
                actual = stat.S_IFMT(row.st_mode), row.st_size
            if actual != expected:
                raise AssertionError((path, actual, expected))

    def listdir():
        for path, expected in dirs.items():
            if ops:
                fh = ops.opendir(path)
                try:
                    if hasattr(ops, "dirents"):
                        names = [row[0] for row in ops.dirents(None, fh)[2:]]
                    else:
                        names = ops.readdir(None, fh)[2:]
                finally:
                    ops.releasedir(None, fh)
            else:
                names = os.listdir(root + path)
            if len(names) != len(expected) or set(names) != expected:
                raise AssertionError(path)

    def readlink():
        for path, expected in links.items():
            actual = ops.readlink(path) if ops else os.readlink(root + path)
            if actual != expected:
                raise AssertionError(path)

    def scandir():
        # Tools walking node_modules typically need types as well as names.
        # DT_UNKNOWN entries force a second syscall per child.
        for path, expected in dirs.items():
            with os.scandir(root + path) as entries:
                seen = set()
                for entry in entries:
                    child = entry.path[len(root):]
                    kind = stat.S_IFDIR if child in dirs else attrs[child][0]
                    if (entry.is_dir(follow_symlinks=False) != (kind == stat.S_IFDIR)
                            or entry.is_symlink() != (kind == stat.S_IFLNK)
                            or entry.is_file(follow_symlinks=False) != (kind == stat.S_IFREG)):
                        raise AssertionError(child)
                    seen.add(entry.name)
                if seen != expected:
                    raise AssertionError(path)

    steps = (lstat, listdir, readlink) if ops else (lstat, listdir, readlink, scandir)
    for i in range(repeat + 1):
        for step in steps:
            with timing(layer, step.__name__, i):
                step()
    if ops:
        profile("getattr", lstat)
        profile("readdir", listdir)


def adapter(count, repeat):
    # Run in a separate process, so CPU and high water RSS exclude the gateway.
    def rss():
        high = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return high if sys.platform == "darwin" else high * 1024

    class TimedGateway(live.astra.Gateway):
        loads = 0

        def tree(self, ref):
            with timing("adapter", "tree", self.loads):
                result = super().tree(ref)
            self.loads += 1
            return result

    before = rss()
    api = TimedGateway(os.environ["ASTRA_URL"], os.environ["ASTRA_TOKEN_FILE"])
    with timing("adapter", "fresh_mount", 0):
        fs = live.FileSystem(api, "shots", Path(os.environ["HOME"]) / "journal")
    with contextlib.closing(fs), contextlib.closing(live.Operations(fs)) as ops:
        emit(nodes=len(fs.nodes), before_peak_bytes=before, mount_peak_bytes=rss())
        scan("adapter", count, repeat, ops=ops)
        emit(scan_peak_bytes=rss())
        for i in range(repeat + 1):
            with timing("adapter", "refresh_unchanged", i):
                fs.refresh()
        for _ in range(repeat):
            tree = api.tree("shots")
        emit(reload_peak_bytes=rss())
        profile("validate_tree", lambda: live.astra.validate_tree(tree))
        with fs.lock:
            profile("restore", lambda: fs._restore(tree))
        emit(profile_peak_bytes=rss())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--packages", type=int, default=200)
    parser.add_argument("--repeat", type=int, default=3, help="passes after the first")
    parser.add_argument("--fuse", action="store_true", help="also test a real Linux FUSE 3 mount")
    args = parser.parse_args()
    if "DRIFT_BIN" not in os.environ or args.packages < 1 or args.repeat < 1:
        parser.error("set DRIFT_BIN and use positive package and repeat counts")
    lab = Mount()
    with contextlib.ExitStack() as stack:
        stack.callback(lab.doCleanups)
        lab.setUp()
        source = lab.root / "fixture"
        attrs, dirs, links = packages(args.packages, source)
        emit(files=len(attrs) - len(links), dirs=len(dirs), links=len(links))
        subprocess.run([os.environ["DRIFT_BIN"], "--store", lab.root / "objects",
                        "push", source, "-b", "shots", "--base", lab.lab.main],
                       stdout=subprocess.DEVNULL, check=True, timeout=180)

        def client(layer, point=""):
            subprocess.run([sys.executable, "-IB", __file__, "--client", layer,
                            str(args.packages), str(args.repeat), point],
                           env=lab.env, check=True, timeout=180)

        client("tmp", source)
        client("adapter")
        if args.fuse:
            start = time.perf_counter_ns()
            with lab.kernel() as point:
                emit(layer="fuse", task="mount_ready", iteration=0,
                     wall_ms=(time.perf_counter_ns() - start) / 1e6)
                client("fuse", point)
        received = lab.lab.meter()["file_bytes"]
        emit(file_bytes=received)
        if received:
            raise AssertionError("metadata scan fetched file contents")


if __name__ == "__main__":
    if sys.argv[1:2] == ["--client"]:
        _, _, layer, n, repeat, root = sys.argv
        if layer == "adapter":
            adapter(int(n), int(repeat))
        else:
            scan(layer, int(n), int(repeat), root)
    else:
        main()
