#!/usr/bin/env python3
"""Mount a live Astra branch in the foreground on Linux with FUSE 3.

Set ASTRA_URL and ASTRA_TOKEN_FILE. Use a dedicated, empty mode 0700 directory.
Unmount from another shell with fusermount3 -u MOUNTPOINT and wait for exit.
"""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import errno
import fcntl
import itertools
import json
import os
import re
import shutil
import sqlite3
import stat
import sys
import time
from dataclasses import dataclass
from functools import wraps
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "mac/Drive")]
if not (ROOT / "mac/Drive/filesystem.py").is_file():
    raise SystemExit("astra-mount: use the source checkout or the full Linux distribution")

import astra
from drive import Sync, journal_folder
from filesystem import ROOT as ROOT_INO, FileSystem, fail, local_name
from journal import PAGE, private_folder


@dataclass
class Handle:
    ino: int
    flags: int
    stale: bool = False


class Volume(FileSystem):
    """Keep a clean open descriptor from following a peer's replacement."""

    def __init__(self, *args, **kwargs):
        self.handles = {}
        super().__init__(*args, **kwargs)

    def _load(self, tree, moved=None):
        prior, entries = self.nodes, self.entries
        super()._load(tree, moved)
        for handle in self.handles.values():
            old, new = prior.get(handle.ino), self.nodes.get(handle.ino)
            if new is None:
                handle.stale = True
            elif old and old.kind == "file" and not old.edit and not new.edit:
                # Local publication and conflict copies transition from an edit
                # to acknowledged content. Only a clean-to-clean change is stale.
                if entries[old.path]["content_id"] != self.entries[new.path]["content_id"]:
                    handle.stale = True


def locked(method):
    # A refresh cannot reassign a path between lookup and the actual operation.
    @wraps(method)
    def call(self, *args, **kwargs):
        with self.fs.lock:
            try:
                return method(self, *args, **kwargs)
            except UnicodeError:
                fail(errno.EILSEQ)
    return call


class Operations:
    """Translate libfuse paths and open handles to the shared drive's inode API."""

    use_ns = True
    flag_nopath = flag_nullpath_ok = True

    def __init__(self, fs, ready=None):
        self.fs = fs
        self.ready = ready
        self.ids = itertools.count(1)
        self.handles = fs.handles

    def init(self, path):
        if self.ready:
            self.ready()

    def _lookup(self, path, fh=None):
        if fh:
            opened = self.handles.get(fh)
            if opened is None:
                fail(errno.EBADF)
            if opened.stale or opened.ino not in self.fs.nodes:
                fail(errno.ESTALE)
            return opened.ino
        if not path or not path.startswith("/"):
            fail(errno.EINVAL)
        ino = ROOT_INO
        if path != "/":
            for part in astra_path(path):
                ino = self.fs.lookup(ino, part)
        return ino

    def _parent(self, path):
        parts = astra_path(path)
        if local_name(path):
            # Mac-only Finder sidecars are ephemeral. Linux fsync promises
            # local durability for every file it allows the caller to create.
            fail(errno.EACCES)
        return self._lookup(path.rpartition("/")[0] or "/"), parts[-1]

    def _handle(self, ino, flags):
        fh = next(self.ids)
        self.handles[fh] = Handle(ino, flags)
        return fh

    @locked
    def getattr(self, path, fh=None):
        ino = self._lookup(path, fh)
        row = self.fs.getattr(ino)
        directory = row["kind"] == "dir"
        mode = row["mode"] | (stat.S_IFDIR if directory else stat.S_IFREG)
        if directory and self.fs.writable and self.fs.scope:
            # Permit a mkdir for the exact grant root. FileSystem still checks
            # every destination, so siblings outside the grant remain denied.
            if self.fs.nodes[ino].path == self.fs.scope.rpartition("/")[0]:
                mode |= stat.S_IWUSR
        size, ns = row["size"], row["mtime"]
        return dict(
            st_ino=ino, st_mode=mode, st_uid=os.getuid(), st_gid=os.getgid(),
            st_nlink=2 if directory else 1, st_size=size, st_blksize=PAGE,
            st_blocks=(size + 511) // 512, st_atime=ns, st_mtime=ns, st_ctime=ns,
        )

    def statfs(self, path):
        # Space for durable dirty pages is a real local constraint.
        values = os.fstatvfs(self.fs.journal.fd)
        return {k: getattr(values, k) for k in (
            "f_bsize", "f_frsize", "f_blocks", "f_bfree", "f_bavail",
            "f_files", "f_ffree", "f_favail", "f_namemax",
        )}

    @locked
    def opendir(self, path):
        ino = self._lookup(path)
        if self.fs.getattr(ino)["kind"] != "dir":
            fail(errno.ENOTDIR)
        return self._handle(ino, os.O_RDONLY)

    @locked
    def readdir(self, path, fh):
        return [".", "..", *(name for name, _ in self.fs.readdir(self._lookup(path, fh)))]

    @locked
    def open(self, path, flags):
        ino = self._lookup(path)
        if self.fs.getattr(ino)["kind"] != "file":
            fail(errno.EISDIR)
        if flags & os.O_ACCMODE:
            self.fs._check(self.fs.nodes[ino].path)
        elif flags & os.O_TRUNC:
            fail(errno.EBADF)
        if flags & os.O_TRUNC:
            self.fs.setattr(ino, size=0)
        return self._handle(ino, flags)

    @locked
    def create(self, path, mode, flags=os.O_RDWR):
        ino = self.fs.create(*self._parent(path), mode, exclusive=True)
        return self._handle(ino, flags)

    @locked
    def read(self, path, size, offset, fh):
        ino = self._lookup(path, fh)
        if self.handles[fh].flags & os.O_ACCMODE == os.O_WRONLY:
            fail(errno.EBADF)
        return self.fs.read(ino, offset, size)

    @locked
    def write(self, path, data, offset, fh, *, append=None):
        ino = self._lookup(path, fh)
        handle = self.handles[fh]
        if handle.flags & os.O_ACCMODE == os.O_RDONLY:
            fail(errno.EBADF)
        if append is None:
            append = bool(handle.flags & os.O_APPEND)
        if append:
            offset = self.fs.getattr(ino)["size"]
        return self.fs.write(ino, offset, data)

    @locked
    def truncate(self, path, length, fh=None):
        ino = self._lookup(path, fh)
        if fh and self.handles[fh].flags & os.O_ACCMODE == os.O_RDONLY:
            fail(errno.EBADF)
        self.fs.setattr(ino, size=length)
        return 0

    @locked
    def chmod(self, path, mode, fh=None):
        self.fs.setattr(self._lookup(path, fh), mode=mode)
        return 0

    @locked
    def utimens(self, path, times=None, fh=None):
        mtime = times[1] if times else time.time_ns()
        if not -(1 << 63) <= mtime < (1 << 63):
            fail(errno.EOVERFLOW)
        self.fs.setattr(self._lookup(path, fh), mtime=mtime)
        return 0

    @locked
    def fsync(self, path, datasync, fh):
        self.fs.fsync(self._lookup(path, fh))
        return 0

    fsyncdir = fsync

    @locked
    def release(self, path, fh):
        if self.handles.pop(fh, None) is None:
            fail(errno.EBADF)
        return 0

    releasedir = release

    @locked
    def mkdir(self, path, mode):
        self.fs.create(*self._parent(path), mode, directory=True)
        return 0

    @locked
    def unlink(self, path):
        self.fs.remove(*self._parent(path))
        return 0

    @locked
    def rmdir(self, path):
        self.fs.remove(*self._parent(path), directory=True)
        return 0

    @locked
    def rename(self, old, new, flags=0):
        if flags not in (0, 1):  # Linux RENAME_NOREPLACE
            fail(errno.EOPNOTSUPP)
        source, dest = self._parent(old), self._parent(new)
        if flags:
            try:
                self.fs.lookup(*dest)
            except FileNotFoundError:
                pass
            else:
                fail(errno.EEXIST)
        self.fs.rename(*source, *dest)
        return 0


def astra_path(path):
    if not path or not path.startswith("/"):
        fail(errno.EINVAL)
    parts = path[1:].split("/")
    if any(p in ("", ".", "..") or "\0" in p for p in parts):
        fail(errno.EINVAL)
    if len(path[1:].encode()) > 4095:
        fail(errno.ENAMETOOLONG)
    return parts


def serve(ops, point):
    os.environ["FUSE_LIBRARY_NAME"] = "fuse3"
    try:
        import mfusepy
    except (ImportError, OSError) as exc:
        raise RuntimeError("install Linux FUSE 3 and mfusepy>=3.2,<4") from exc
    if mfusepy.fuse_version_major != 3:
        raise RuntimeError("expected FUSE 3")

    class Linux(mfusepy.FUSE):
        # mfusepy 3.2 otherwise drops renameat2 flags and some file handles.
        truncate_fuse_3 = mfusepy.FUSE.ftruncate

        def rename_fuse_3(self, old, new, flags):
            return ops.rename(os.fsdecode(old), os.fsdecode(new), flags)

        def write(self, path, buf, count, offset, fip):
            fi = fip.contents
            return ops.write(None, ctypes.string_at(buf, count), offset, fi.fh,
                             append=bool(fi.flags & os.O_APPEND))

        def chmod_fuse_3(self, path, mode, fip):
            fh = fip.contents.fh if fip else None
            return ops.chmod(os.fsdecode(path) if path else None, mode, fh)

        def utimens_fuse_3(self, path, buf, fip):
            times = None
            if buf:
                ns = buf[1].tv_nsec
                if ns == (1 << 30) - 2:  # UTIME_OMIT
                    return 0
                if ns != (1 << 30) - 1:  # UTIME_NOW
                    times = (None, buf[1].tv_sec * 10**9 + ns)
            fh = fip.contents.fh if fip else None
            return ops.utimens(os.fsdecode(path) if path else None, times, fh)

    Linux(
        ops, str(point), fsname="astra", foreground=True, nothreads=True,
        use_ino=True, hard_remove=True, default_permissions=True, ro=not ops.fs.writable,
        nosuid=True, nodev=True, noexec=True, direct_io=True,
        attr_timeout=0, entry_timeout=0, negative_timeout=0,
    )


def mounted(point):
    # A bind mount can have the same device number as its parent.
    with open("/proc/self/mountinfo", "rb") as mounts:
        for line in mounts:
            path = re.sub(rb"\\([0-7]{3})", lambda m: bytes([int(m[1], 8)]), line.split()[4])
            if path == os.fsencode(point):
                return True
    return False


@contextlib.contextmanager
def private(path, *, parents=False):
    fd = os.open("/", astra.DIRECTORY)
    try:
        for index, part in enumerate(path.parts[1:], 1):
            if index == len(path.parts) - 1:
                parent = os.fstat(fd)
                astra.require(
                    parent.st_uid in (0, os.getuid())
                    and (not parent.st_mode & 0o022 or parent.st_mode & stat.S_ISVTX),
                    "choose a trusted parent directory",
                )
            if parents or index == len(path.parts) - 1:
                with contextlib.suppress(FileExistsError):
                    os.mkdir(part, 0o700, dir_fd=fd)
            child = os.open(part, astra.DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = child
        info = os.fstat(fd)
        astra.require(
            info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == 0o700,
            "use an owned mode 0700 directory",
        )
        yield fd
    finally:
        os.close(fd)


@contextlib.contextmanager
def mountpoint(path):
    if mounted(path):
        fail(errno.EBUSY)
    with private(path) as fd:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

        def validate():
            if mounted(path) or os.listdir(fd):
                fail(errno.EBUSY)
            info = os.fstat(fd)
            if (not os.path.samestat(info, path.lstat()) or path.resolve(strict=True) != path
                    or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700):
                fail(errno.ESTALE)

        validate()
        yield validate


def run(args):
    if sys.platform != "linux" or os.getuid() == 0 or os.geteuid() != os.getuid():
        raise astra.Error("run as an ordinary Linux user")
    if not Path("/dev/fuse").is_char_device() or not shutil.which("fusermount3"):
        raise astra.Error("need /dev/fuse and fusermount3")
    branch = astra.branch(args.branch)
    point, state = (Path(os.path.abspath(p)) for p in (args.mountpoint, args.state_dir))
    token = os.getenv("ASTRA_TOKEN_FILE")
    astra.require(token, "set ASTRA_TOKEN_FILE to a private token file")
    astra.require(
        not state.is_relative_to(point) and not point.is_relative_to(state)
        and not Path.cwd().is_relative_to(point)
        and not Path(token).resolve().is_relative_to(point),
        "keep state, token and working directory separate from the mountpoint",
    )
    with (
        mountpoint(point) as validate,
        private(state, parents=True),
        contextlib.closing(astra.Gateway(os.getenv("ASTRA_URL"), token)) as api,
    ):
        astra.require(
            api.token_stat.st_nlink == 1 and stat.S_IMODE(api.token_stat.st_mode) in (0o400, 0o600),
            "use a single-link token file with mode 0400 or 0600",
        )
        # A read-only session cannot consume or publish a writable session's journal.
        root = private_folder(state / "ReadOnly") if args.read_only else state
        folder = journal_folder(root, api, branch, False)
        fs = Volume(api, branch, folder, writable=not args.read_only)
        sync = Sync(fs)

        def ready():
            sync.thread.start()
            print(json.dumps(dict(fs.status(), mountpoint=str(point), branch=branch)), flush=True)

        try:
            astra.require(fs.writable or args.read_only, "no write grant, use --read-only")
            validate()
            serve(Operations(fs, ready), point)
        finally:
            clean = sync.finish()
        if not clean:
            print(
                "astra-mount: save status uncertain, remount with the same state and token",
                file=sys.stderr,
            )
            return 2
    return 0


def main(argv=None):
    default = Path(os.getenv("XDG_STATE_HOME") or Path.home() / ".local/state") / "astra-mount"
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("mountpoint", type=Path)
    parser.add_argument("-b", "--branch", default=os.getenv("ASTRA_BRANCH", "main"))
    parser.add_argument(
        "--state-dir", type=Path, default=os.getenv("ASTRA_MOUNT_STATE_DIR") or default,
        help="private journal directory outside the mountpoint",
    )
    parser.add_argument("--read-only", action="store_true", help="follow updates without writing")
    args = parser.parse_args(argv)
    prior = os.umask(0o077)
    try:
        return run(args)
    except (OSError, RuntimeError, sqlite3.Error, astra.Error) as exc:
        print(f"astra-mount: {exc}", file=sys.stderr)
        return 1
    except (ValueError, TypeError, KeyError, OverflowError, RecursionError):
        print("astra-mount: invalid configuration, journal or gateway response", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    finally:
        os.umask(prior)


if __name__ == "__main__":
    sys.exit(main())
