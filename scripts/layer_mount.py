#!/usr/bin/env python3
"""Foreground Linux FUSE 3 mount for a disposable, fixed-length v2 layer."""

from __future__ import annotations

import argparse
from collections import Counter
from contextlib import contextmanager
import errno
import fcntl
import itertools
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "labs/layer")]
MAX_IO = 4 << 20


def fail(code):
    raise OSError(code, os.strerror(code))


def register(root):
    base = root / "base"
    if not stat.S_ISDIR(base.lstat().st_mode):
        fail(errno.ENOTDIR)
    files = {}
    with os.scandir(base) as entries:
        for entry in entries:
            if not re.fullmatch(r"[1-9][0-9]{0,6}", entry.name) or int(entry.name) > 1_000_000:
                fail(errno.EINVAL)
            info = entry.stat(follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode):
                fail(errno.EINVAL)
            files[int(entry.name)] = info
    return files


def call(method, *args):
    try:
        return method(*args)
    except (EOFError, ConnectionError, RuntimeError, ValueError) as exc:
        raise OSError(errno.EIO, "layer communication failed") from exc


class Operations:
    """Only a fixed set of regular files. All paths and handles share one writer."""

    use_ns = True

    def __init__(self, client, files, readonly=False, *, pipeline_stat=False):
        self.client = client
        self.readonly = readonly
        self.names = {}
        self.sizes = {}
        self.times = {}
        self.handles = {}
        self.ids = itertools.count(1)
        self.dirty = False
        self._state = threading.Condition()
        self._users = Counter()
        self._pending = set()
        self._generation = 0
        ordered = sorted(files)
        sizes = None
        if pipeline_stat and len(ordered) > 1:
            sizes = call(client.sizes, ordered)
            if not isinstance(sizes, list) or len(sizes) != len(ordered):
                fail(errno.EIO)
        for index, ident in enumerate(ordered):
            info = files[ident]
            size = sizes[index] if sizes is not None else call(client.size, ident)
            if size != info.st_size:
                fail(errno.EIO)
            self.names["/volume" if ident == 1 else f"/file-{ident}"] = ident
            self.sizes[ident] = info.st_size
            self.times[ident] = info.st_mtime_ns

    def init(self, path):
        print(json.dumps(dict(ready=True, files=len(self.names), writable=not self.readonly)),
              flush=True)

    def _file(self, path):
        if path == "/":
            fail(errno.EISDIR)
        ident = self.names.get(path)
        if ident is None:
            fail(errno.ENOENT)
        return ident

    def _handle(self, fh):
        if fh not in self.handles:
            fail(errno.EBADF)
        return self.handles[fh]

    @contextmanager
    def _using(self, fh):
        # Release removes the handle immediately but waits for its users.
        with self._state:
            handle = self._handle(fh)
            self._users[fh] += 1
        try:
            yield handle
        finally:
            with self._state:
                self._users[fh] -= 1
                if not self._users[fh]:
                    del self._users[fh]
                    if fh not in self.handles:
                        self._state.notify_all()

    def _drain(self):
        # Under _state. Wait only for writes already admitted, so a stream
        # of later writes cannot starve a read or a barrier.
        if self._pending:
            prior = self._pending.copy()
            while not prior.isdisjoint(self._pending):
                self._state.wait()

    def getattr(self, path, fh=None):
        if path == "/" and not fh:
            return dict(st_ino=1, st_mode=stat.S_IFDIR | 0o500, st_nlink=2, st_size=4096,
                        st_uid=os.getuid(), st_gid=os.getgid())
        with self._state:
            ident = self._handle(fh)[0] if fh else self._file(path)
            size, stamp = self.sizes[ident], self.times[ident]
        return dict(st_ino=ident + 1, st_mode=stat.S_IFREG | (0o400 if self.readonly else 0o600),
                    st_uid=os.getuid(), st_gid=os.getgid(), st_nlink=1, st_size=size,
                    st_blocks=(size + 511) // 512, st_blksize=4096,
                    st_atime=stamp, st_ctime=stamp, st_mtime=stamp)

    def readdir(self, path, fh):
        if path != "/":
            self._file(path)
            fail(errno.ENOTDIR)
        return [".", "..", *[name[1:] for name in self.names]]

    def open(self, path, flags):
        ident = self._file(path)
        if self.readonly and flags & (os.O_ACCMODE | os.O_TRUNC):
            fail(errno.EROFS)
        if flags & (os.O_TRUNC | os.O_APPEND):
            fail(errno.EINVAL)
        with self._state:
            fh = next(self.ids)
            self.handles[fh] = (ident, flags)
            return fh

    def truncate(self, path, length, fh=None):
        if self.readonly:
            fail(errno.EROFS)
        with self._state:
            ident = self._handle(fh)[0] if fh else self._file(path)
        if length != self.sizes[ident]:
            fail(errno.EINVAL)
        return 0

    def read(self, path, size, offset, fh):
        with self._using(fh) as (ident, flags):
            if flags & os.O_ACCMODE == os.O_WRONLY:
                fail(errno.EBADF)
            if offset < 0 or not 0 <= size <= MAX_IO:
                fail(errno.EINVAL)
            size = min(size, self.sizes[ident] - offset)
            if size <= 0:
                return b""
            with self._state:
                self._drain()
            data = call(self.client.read, ident, offset, size)
            if not isinstance(data, bytes) or len(data) != size:
                fail(errno.EIO)
            return data

    def write(self, path, data, offset, fh):
        with self._using(fh) as (ident, flags):
            if self.readonly:
                fail(errno.EROFS)
            if flags & os.O_ACCMODE == os.O_RDONLY:
                fail(errno.EBADF)
            if offset < 0 or len(data) > MAX_IO:
                fail(errno.EINVAL)
            if offset + len(data) > self.sizes[ident]:
                fail(errno.EFBIG)
            if not data:
                return 0
            ticket = object()
            with self._state:
                self._pending.add(ticket)
            try:
                if call(self.client.write, ident, offset, data) != len(data):
                    fail(errno.EIO)
                with self._state:
                    self.times[ident] = time.time_ns()
                    self._generation += 1
                    self.dirty = True
            finally:
                with self._state:
                    self._pending.remove(ticket)
                    self._state.notify_all()
            if flags & (os.O_SYNC | os.O_DSYNC):
                self._sync()
            return len(data)

    def _sync(self, *, force=True):
        if self.readonly:
            return
        with self._state:
            self._drain()
            if not force and not self.dirty:
                return
            target = self._generation
        # GroupLayer owns the pipe and the barrier. Never serialize its
        # callers here or mark a write that raced the reply as clean.
        call(self.client.sync)
        with self._state:
            if self._generation == target:
                self.dirty = False

    def fsync(self, path, datasync, fh):
        with self._using(fh):
            self._sync()
        return 0

    def flush(self, path, fh):
        # Duplicated descriptors can flush repeatedly. A failed sync leaves
        # the generation dirty so another close cannot silently skip it.
        with self._using(fh) as (_, flags):
            if flags & os.O_ACCMODE:
                self._sync(force=False)
        return 0

    def release(self, path, fh):
        with self._state:
            self._handle(fh)
            del self.handles[fh]
            while self._users[fh]:
                self._state.wait()
        return 0


def mounted(point):
    with open("/proc/self/mountinfo", "rb") as mounts:
        for line in mounts:
            name = re.sub(rb"\\([0-7]{3})", lambda m: bytes([int(m[1], 8)]), line.split()[4])
            if name == os.fsencode(point):
                return True
    return False


def run(args):
    if sys.platform != "linux" or os.getuid() == 0 or os.geteuid() != os.getuid():
        raise RuntimeError("run as an ordinary Linux user")
    if not Path("/dev/fuse").is_char_device() or not shutil.which("fusermount3"):
        raise RuntimeError("need /dev/fuse and fusermount3")
    os.environ["FUSE_LIBRARY_NAME"] = "fuse3"
    import mfusepy
    grouped = getattr(args, "group_sync", False)
    if grouped:
        from layer_group import GroupLayer as Layer
    else:
        from layer_client import Layer

    if mfusepy.fuse_version_major != 3:
        raise RuntimeError("need FUSE 3")
    binary = args.bin.resolve(strict=True)
    root = args.root.resolve(strict=True)
    point = Path(os.path.abspath(args.mountpoint))
    if (point.resolve() != point or point.is_relative_to(root) or root.is_relative_to(point)
            or binary.is_relative_to(point) or Path.cwd().is_relative_to(point)):
        raise ValueError("use a separate mountpoint without symlinks")
    files = register(root)
    point.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(point, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or info.st_mode & 0o022 or mounted(point) or os.listdir(fd):
            raise ValueError("use an empty, owned mountpoint without group or public write access")
        with Layer(binary, root, readonly=args.read_only) as client:
            ops = Operations(client, files, args.read_only,
                             pipeline_stat=getattr(args, "pipeline_stat", False))
            if not os.path.samestat(info, point.lstat()) or os.listdir(fd):
                fail(errno.ESTALE)
            mfusepy.FUSE(ops, str(point), fsname="astra-layer", foreground=True, nothreads=not grouped,
                         default_permissions=True, use_ino=True, direct_io=True, ro=args.read_only,
                         nodev=True, nosuid=True, noexec=True, attr_timeout=0, entry_timeout=0,
                         negative_timeout=0)
    finally:
        os.close(fd)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--bin", type=Path, required=True)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--mountpoint", type=Path, required=True)
    parser.add_argument("--read-only", action="store_true")
    parser.add_argument("--pipeline-stat", action="store_true",
                        help="pipeline file checks during initial registration")
    parser.add_argument("--group-sync", action="store_true",
                        help="use threaded callbacks and share concurrent native barriers")
    prior = os.umask(0o077)
    try:
        run(parser.parse_args(argv))
        return 0
    except (ImportError, OSError, RuntimeError, ValueError, EOFError) as exc:
        print(f"layer-mount: {exc}", file=sys.stderr)
        return 1
    finally:
        os.umask(prior)


if __name__ == "__main__":
    sys.exit(main())
