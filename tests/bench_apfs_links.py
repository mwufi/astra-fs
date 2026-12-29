"""Run python3 -IB tests/bench_apfs_links.py on a Mac with local APFS.

Compare warm reads through equal-length paths. The exclusive-rename arm only
substitutes publication on a successful first install. It cannot test recovery
after a crash, where the existing journal expects the staged link to survive.
No mount, background helper, change observer, gateway or live credentials.
"""

import argparse
import ctypes
import hashlib
import json
import os
from pathlib import Path
import random
import statistics
import sys
import tempfile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from mac.Local import bench_working_folder as bench
from scripts import astra_sync as sync

ARMS = ("ordinary", "installed", "probe", "exclusive")
METRICS = ("list_stat_ms", "open_read_close_ms")


def install(folder, files, exclusive):
    """Use the real ledger, stage, fsync and cleanup in both installed arms."""
    link = os.link
    rename = ctypes.CDLL(None, use_errno=True).renameatx_np
    rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    published = []

    def publish(src, dst, *, src_dir_fd, dst_dir_fd, **kwargs):
        if src == "new":
            published.append(dst)
            if exclusive:
                if rename(src_dir_fd, b"new", dst_dir_fd, os.fsencode(dst), 0x4):  # RENAME_EXCL
                    err = ctypes.get_errno()
                    raise OSError(err, os.strerror(err))
                return
        link(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd, **kwargs)

    args = sync.arguments([str(folder), "--state-dir", str(folder.parent / "state")])
    with (
        sync.workspace(
            args, "fixture", pipe_token=True, guard_open_files=True, local_wal=True
        ) as work,
        patch.object(os, "link", publish),
    ):
        for name, data in files.items():
            entry = {"id": hashlib.sha256(data).hexdigest(), "size": len(data)}
            work.install(name, None, entry, lambda sink: sink.write(data))
        bench.check(work.ledger.get("local") is None, "incomplete install")
    bench.check(published == list(files), "unexpected publication path")


def direct(folder, files, probe):
    folder.mkdir(parents=True, mode=0o700)
    with sync.directory(None, folder.parts[1:]) as fd:
        for name, data in files.items():
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            with os.fdopen(os.open(name, flags, 0o600, dir_fd=fd), "wb") as out:
                out.write(data)
                out.flush()
                os.fsync(out.fileno())
            if probe:
                before = sync.info(fd, name)
                os.link(name, ".probe", src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
                sync.Folder.unlink_idle(fd, ".probe")
                after = sync.info(fd, name)
                bench.check(sync.stamp(before)[:4] == sync.stamp(after)[:4], "probe changed file")


def run(pairs, seed):
    sources = bench.fixture(512, 4096)
    files = {p: sources[p] for p in sorted(sources) if p != "large.bin"}
    rng = random.Random(seed)
    order = list(ARMS)
    rng.shuffle(order)
    rounds = []
    with tempfile.TemporaryDirectory(prefix="astra-apfs-") as tmp:
        root = sync.physical(tmp)
        with sync.directory(None, root.parts[1:]) as fd:
            bench.check(sync._local_apfs(fd), "requires local writable APFS")
        paths = {}
        for i, arm in enumerate(order):
            key = hashlib.sha256(str(i).encode()).hexdigest()
            folder = root / ".astra-fs" / "Offline" / key / bench.offline.NAME
            paths[arm] = folder
            if arm in ("ordinary", "probe"):
                direct(folder, files, arm == "probe")
            else:
                install(folder, files, arm == "exclusive")
            bench.check(sorted(os.listdir(folder)) == list(files), "unequal file sets")
            for name in files:
                st = (folder / name).stat()
                bench.check(st.st_nlink == 1 and st.st_mode & 0o777 == 0o600, "unexpected metadata")
        for path in paths.values():
            bench.read(path, sources)
        for _ in range(pairs // len(ARMS)):
            # Each arm occupies each timing position once per block.
            rng.shuffle(order)
            block = [order[i:] + order[:i] for i in range(len(order))]
            rng.shuffle(block)
            for sequence in block:
                row = {}
                for arm in sequence:
                    result = bench.read(paths[arm], sources)
                    row[arm] = {key: result[key] for key in METRICS}
                rounds.append(row)

    summary = {}
    for key in METRICS:
        summary[key] = {}
        for arm in ARMS:
            values = [r[arm][key] for r in rounds]
            delta = [r[arm][key] - r["ordinary"][key] for r in rounds]
            summary[key][arm] = dict(
                median=round(statistics.median(values), 4),
                paired_delta=round(statistics.median(delta), 4),
                slower_pairs=sum(d > 0 for d in delta),
            )
    return dict(files=512, size=4096, pairs=pairs, seed=seed, summary=summary, rounds=rounds)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pairs", type=int, default=24)
    parser.add_argument("--seed", type=int, default=26)
    options = parser.parse_args()
    if sys.platform != "darwin" or options.pairs not in range(4, 101, 4):
        parser.error("requires macOS and a multiple of four pairs from 4 to 100")
    print(json.dumps(run(options.pairs, options.seed), indent=2))
