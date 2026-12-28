"""Serve a pinned Blood revision through the existing Linux FUSE bindings.

From the checkout root, after building the native binary, run:

    python3 bridges/mount.py --bin ./drift --store ./bucket mount main ./mnt
    python3 bridges/mount.py --bin ./drift --store ./bucket mount main ./mnt --spool ./pending
    python3 bridges/mount.py --bin ./drift --store ./bucket recover ./pending rescue

The host only maps syscalls onto an overlay. Blood handles the object format,
range reads and conditional publication through its head/index/cat/seal commands.
Namespace changes are volatile until clean unmount. A failed seal retains the
spool and pending.json so the writer can retry against its original base.
"""

from __future__ import annotations

import argparse
import errno
import json
import os
import re
import subprocess
import sys
from functools import lru_cache
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from reference.driftfs import mount as fuse
from reference.driftfs.layout import check_tree

ID = re.compile(r"[0-9a-f]{64}")
FRAME = 128 * 1024


def revision_id(raw: bytes) -> str:
    value = raw.decode("ascii").strip()
    if not ID.fullmatch(value):
        raise ValueError("expected exactly one Blood commit ID")
    return value


class Engine:
    def __init__(self, binary, store):
        self.binary = Path(binary).expanduser().resolve(strict=True)
        self.store = str(store)

    def run(self, *args):
        result = subprocess.run(
            [str(self.binary), "--store", self.store, *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            check=True,
        )
        return result.stdout

    def seal(self, spool, branch):
        if ID.fullmatch(branch):
            raise ValueError("a writable mount needs a branch")
        return revision_id(self.run("seal", "--", branch, str(spool)))


class Snapshot:
    def __init__(self, engine, revision):
        self.engine = engine
        self.id = revision if ID.fullmatch(revision) else revision_id(engine.run("head", revision))
        self.entries = json.loads(engine.run("index", self.id))
        check_tree(self.entries)
        # Each view is immutable. Cache up to 512 128 KiB frames per mount.
        self._cached = lru_cache(maxsize=512)(self._fetch)

    def _fetch(self, path, offset, length):
        try:
            block = self.engine.run(
                "cat", "--offset", str(offset), "--length", str(length), "--", self.id, path
            )
        except subprocess.CalledProcessError as exc:
            raise OSError(errno.EIO, "Blood range read failed") from exc
        if len(block) != length:
            raise OSError(errno.EIO, "short or oversized Blood range read")
        return block

    def read(self, path, offset, length):
        size = self.entries[path]["size"]
        if offset < 0 or length < 0:
            raise OSError(errno.EINVAL, "negative file range")
        end = min(size, offset + length)
        if offset >= end:
            return b""
        if end - offset > FRAME:
            return self._fetch(path, offset, end - offset)
        start = offset // FRAME * FRAME
        result = bytearray()
        for pos in range(start, end, FRAME):
            frame = self._cached(path, pos, min(FRAME, size - pos))
            result.extend(frame[max(0, offset - pos) : end - pos])
        return bytes(result)


def mount(engine, revision, mountpoint, spool=None):
    if spool and ID.fullmatch(revision):
        raise ValueError("a writable mount needs a branch")
    target = Path(mountpoint).resolve(strict=True)
    if engine.binary.is_relative_to(target):
        raise ValueError("the executable cannot be inside its own mount")
    cache = os.getenv("DRIFT_CACHE")
    if cache and Path(cache).resolve().is_relative_to(target):
        raise ValueError("keep DRIFT_CACHE outside the mount")
    if "://" not in engine.store:
        root = Path(engine.store).expanduser().resolve()
        if target.is_relative_to(root) or root.is_relative_to(target):
            raise ValueError("the mount and the store must be separate")
        if spool and Path(spool).resolve().is_relative_to(root):
            raise ValueError("keep the spool outside the store")
    view = Snapshot(engine, revision)
    print(f"pinned {view.id}", file=sys.stderr, flush=True)

    def publish(_entries, _dirty):
        # Overlay.finish has closed pending.json before calling this function.
        print(engine.seal(spool, revision), flush=True)

    fuse.mount(view, str(target), spool, publish if spool else None)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--bin", required=True, help="path to the Blood executable")
    parser.add_argument("--store", required=True)
    sub = parser.add_subparsers(dest="action", required=True)
    serve = sub.add_parser("mount", help="serve a foreground mount")
    serve.add_argument("revision")
    serve.add_argument("mountpoint")
    serve.add_argument("--spool", help="enable writes, using a new private directory")
    rescue = sub.add_parser("recover", help="retry a failed seal from a trusted spool")
    rescue.add_argument("spool")
    rescue.add_argument("branch")
    options = parser.parse_args(argv)
    try:
        engine = Engine(options.bin, options.store)
        if options.action == "recover":
            spool = Path(options.spool).resolve(strict=True)
            info = spool.stat()
            if info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise ValueError("expected a private spool owned by this user")
            print(engine.seal(spool, options.branch))
        else:
            mount(engine, options.revision, options.mountpoint, options.spool)
    except subprocess.CalledProcessError as exc:
        print(f"Blood command {exc.cmd[3]!r} failed", file=sys.stderr)
        return exc.returncode if exc.returncode > 0 else 1
    except (OSError, ValueError, RuntimeError, KeyError) as exc:
        print(f"drift mount: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
