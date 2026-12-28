"""Replay seeded edits on a scratch directory and a real writable FUSE mount."""

import argparse
import os
import subprocess
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path
from random import Random

from live_posix import BRIDGE, require

NAMES = ["file", *(f"foo-{i}" for i in range(7)), "hé", "--help", "space name"]
OPS = ("write", "pwrite", "truncate", "append", "unlink", "rename", "recreate", "fsync", "fsyncdir")


def catalog(root):
    return {p.name: (p.stat().st_mode & 0o777, p.read_bytes()) for p in root.iterdir()}


def compare(expected, root):
    actual = catalog(root)
    wrong = sorted(k for k in expected.keys() | actual.keys() if expected.get(k) != actual.get(k))
    require(not wrong, f"different names, modes or bytes at {wrong}")


def edit(path, op, data, offset, target):
    if op == "write":
        path.write_bytes(data)
    elif op == "pwrite":
        with path.open("r+b", buffering=0) as f:
            require(os.pwrite(f.fileno(), data, offset) == len(data), "short positional write")
    elif op == "truncate":
        os.truncate(path, offset)
    elif op == "append":
        with path.open("ab", buffering=0) as f:
            require(f.write(data) == len(data), "short append")
    elif op == "unlink":
        path.unlink()
    elif op == "rename":
        path.replace(path.with_name(target))
    elif op == "recreate":
        with path.open("r+b", buffering=0) as old:
            path.unlink()
            path.write_bytes(data)
            os.pwrite(old.fileno(), b"unlinked", 0)
            require(os.pread(old.fileno(), 8, 0) == b"unlinked", "lost open inode")
    elif op == "fsync":
        with path.open("rb", buffering=0) as f:
            os.fsync(f.fileno())
    elif op == "fsyncdir":
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def replay(scratch, mnt, seed, steps):
    rng = Random(seed)
    counts = Counter()
    expected = catalog(scratch)
    compare(expected, mnt)
    for step in range(1, steps + 1):
        name = rng.choice(NAMES)
        op = rng.choice(OPS) if name in expected else "write"
        data = rng.randbytes(rng.randrange(1, 10240))
        offset = 0
        if op in ("pwrite", "truncate"):
            # Include moves past EOF to exercise holes and zero extension.
            offset = rng.randrange(len(expected[name][1]) + (500 if op == "pwrite" else 1024))
        target = rng.choice(NAMES) if op == "rename" else None
        try:
            for directory in (scratch, mnt):
                edit(directory / name, op, data, offset, target)
            expected = catalog(scratch)
            compare(expected, mnt)
        except Exception as exc:
            raise RuntimeError(f"seed={seed} step={step} op={op} path={name!r}") from exc
        counts[op] += 1
    return counts


def exercise(binary, seed, steps):
    binary = Path(binary).resolve(strict=True)
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        scratch, store, mnt, spool = (root / p for p in ("scratch", "store", "mnt", "spool"))
        mnt.mkdir()
        scratch.mkdir()
        (scratch / "file").write_bytes(b"12345678")
        env = dict(os.environ, DRIFT_STORE=str(store), FUSE_LIBRARY_NAME="fuse3")
        env.pop("DRIFT_CACHE", None)

        def cli(*args):
            return subprocess.check_output([binary, *args], env=env, timeout=30).strip()

        original = catalog(scratch)
        base = cli("push", scratch)
        cmd = [
            sys.executable,
            BRIDGE,
            "--bin",
            binary,
            "--store",
            store,
            "mount",
            "main",
            mnt,
            "--spool",
            spool,
        ]
        proc = subprocess.Popen(cmd, env=env)
        try:
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline and proc.poll() is None and not os.path.ismount(mnt):
                time.sleep(0.05)
            require(os.path.ismount(mnt), "kernel mount failed")
            counts = replay(scratch, mnt, seed, steps)
            require(cli("head", "main") == base, "published before unmount")
            subprocess.run(["fusermount3", "-u", mnt], check=True, timeout=10)
            require(proc.wait(timeout=30) == 0, "publish failed")
        finally:
            if os.path.ismount(mnt):
                subprocess.run(["fusermount3", "-uz", mnt], check=False, timeout=10)
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=10)

        tip = cli("head", "main")
        require(tip != base and not spool.exists(), "missing publication or leftover spool")
        cli("verify", "--history", tip)
        require(cli("checkout", tip, root / "cold") == tip, "wrong checkout revision")
        compare(catalog(scratch), root / "cold")
        require(cli("checkout", base, root / "original") == base, "wrong base revision")
        compare(original, root / "original")
        print(
            f"FUSE differential and cold checkout passed, seed={seed} steps={steps} {dict(counts)}"
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary")
    parser.add_argument("--seed", type=int, default=2728)
    parser.add_argument("--steps", type=int, default=600)
    options = parser.parse_args()
    if not 1 <= options.steps <= 10000:
        parser.error("use 1 to 10000 steps")
    exercise(options.binary, options.seed, options.steps)
