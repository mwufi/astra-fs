#!/usr/bin/env python3
"""Mount a live Astra branch or immutable commit on Linux with FUSE 3.

Set ASTRA_URL and ASTRA_TOKEN_FILE. Use a dedicated, empty mode 0700 directory.
Unmount from another shell with fusermount3 -u MOUNTPOINT and wait for exit.
"""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import errno
import fcntl
import hashlib
import itertools
import json
import os
import re
import shutil
import sqlite3
import stat
import sys
import time
from collections import Counter
from dataclasses import dataclass
from functools import wraps
from pathlib import Path
from types import MappingProxyType

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "mac/Drive"), str(ROOT / "bridges")]
if not (ROOT / "mac/Drive/filesystem.py").is_file():
    raise SystemExit("astra-mount: use the source checkout or the full Linux distribution")

import astra
from astra_live import FileSystem
from drive import Sync, journal_folder
from filesystem import ROOT as ROOT_INO
from filesystem import fail, local_name
from journal import PAGE, Pages, private_folder
from linux_handles import FuseRequests, Unlinked

FILE_TYPES = {"dir": stat.S_IFDIR, "file": stat.S_IFREG, "link": stat.S_IFLNK}


@dataclass(frozen=True)
class PreloadedPages:
    """Keep one verified batch outside the ordinary range cache."""
    pages: Pages
    pin: str
    files: MappingProxyType
    batch_bytes: int

    @property
    def received(self):
        return self.batch_bytes + self.pages.received

    def part(self, pin, path, size, start, end):
        data = self.files.get(path) if pin == self.pin else None
        if data is None:
            return self.pages.part(pin, path, size, start, end)
        if len(data) != size:
            fail(errno.EIO)
        if not 0 <= start <= end <= size:
            fail(errno.EINVAL)
        return data[start:end]


class PreloadGateway(astra.Gateway):
    """Negotiate the opt-in extension in the filesystem's existing access request."""

    batch_small = False

    def json(self, target, *args, **kwargs):
        result = super().json(target, *args, **kwargs)
        if target == "access":
            self.batch_small = result.get("batch_small") is True
        return result

    def preload(self, fs):
        astra.require(fs.pinned and not fs.writable and fs.pin == fs.ref,
                      "small-file preload requires a read-only commit")
        astra.require(self.batch_small, "gateway must enable --batch-small for --preload-small")
        pin = astra.commit(fs.pin)
        if isinstance(fs.pages, PreloadedPages):
            return
        paths, total = [], 0
        # Take a sorted prefix. Count escaped JSON path bytes and separators
        # incrementally to avoid encoding the growing array for each file.
        length = len(astra.encode({"commit": pin, "paths": []}))
        for path in sorted(fs.entries):
            entry = fs.entries[path]
            if entry["kind"] != "file" or not 0 < entry["size"] <= 16 << 10:
                continue
            length += len(astra.encode(path)) + (1 if paths else 0)
            if len(paths) >= 2048 or length > 256 << 10 or total + entry["size"] > 1 << 20:
                break
            paths.append(path)
            total += entry["size"]
        if not paths:
            return

        request = astra.encode({"commit": pin, "paths": paths})
        refusal = astra.encode({"error": "unsupported_small_layout"})
        response, body = self.request(
            "POST", "small", body=request, limit=total, error_limits={422: len(refusal)},
            headers={"Content-Type": "application/json", "X-Astra-Report-Layout": "1"},
        )
        if response.status == 422:
            # Only a preflight refusal for this exact selection permits lazy reads.
            astra.require(
                response.getheader("Content-Type") == "application/json" and body == refusal
                and response.getheader("X-Astra-Commit") == pin
                and response.getheader("X-Astra-SHA256") is None
                and response.getheader("X-Astra-Request-SHA256") == hashlib.sha256(request).hexdigest(),
                "invalid small-file layout refusal",
            )
            return
        astra.require(
            response.status == 200 and response.getheader("Content-Type") == "application/octet-stream"
            and response.getheader("X-Astra-Commit") == pin and isinstance(body, bytes) and len(body) == total
            and response.getheader("X-Astra-SHA256") == hashlib.sha256(body).hexdigest(),
            "invalid small-file response",
        )
        # The tree omits locators. Reconstruct the single-chunk content_id
        # for every file before exposing any of the batch to readers.
        verified = {}
        offset = 0
        for path in paths:
            entry = fs.entries[path]
            size = entry["size"]
            data = body[offset:offset + size]
            digest = hashlib.sha256(b"astra-content-v1\0" + hashlib.sha256(data).digest()
                                    + size.to_bytes(8, "big")).hexdigest()
            astra.require(digest == entry["content_id"], "small-file content mismatch")
            verified[path] = data
            offset += size
        fs.pages = PreloadedPages(fs.pages, pin, MappingProxyType(verified), total)


@dataclass
class Handle:
    ino: int
    flags: int


def locked(method):
    # A refresh cannot reassign a path between lookup and the actual operation.
    @wraps(method)
    def call(self, *args, **kwargs):
        with self.fs.lock:
            try:
                return method(self, *args, **kwargs)
            except UnicodeError:
                fail(errno.EILSEQ)
            except astra.Interrupted:
                fail(errno.ENETDOWN)
            except (astra.Error, sqlite3.Error):
                fail(errno.EIO)
    return call


class Operations:
    """Translate libfuse paths and open handles to the shared drive's inode API."""

    use_ns = True
    flag_nopath = flag_nullpath_ok = True

    def __init__(self, fs, ready=None):
        self.fs = fs
        self.ready = ready
        self.ids = itertools.count(1)
        self.handles = {}
        self.opens = Counter()
        self.unlinked = Unlinked(fs)
        self.requests = FuseRequests()

    def close(self):
        with self.fs.lock:
            self.handles.clear()
            self.opens.clear()
            self.requests.aliases.clear()
            self.unlinked.close()

    def init(self, path):
        if self.ready:
            self.ready()

    def init_with_config(self, conn, config):
        import mfusepy
        if config is not None and self.fs.writable and self.requests.install(mfusepy._libfuse):
            config.hard_remove = False
        self.init("/")

    def _lookup(self, path, fh=None):
        # libfuse supplies a private path for fchmod/futimens without an fh,
        # including the getattr in that SETATTR. Never resolve it on LOOKUP.
        if not fh and self.requests.aliases and self.requests.opcode == self.requests.SETATTR:
            ino = self.requests.aliases.get(path)
            if ino is not None:
                if ino not in self.unlinked:
                    fail(errno.ESTALE)
                return ino
        if fh:
            opened = self.handles.get(fh)
            if opened is None:
                fail(errno.EBADF)
            if opened.ino not in self.fs.nodes and opened.ino not in self.unlinked:
                fail(errno.ESTALE)
            return opened.ino
        if not path or not path.startswith("/"):
            fail(errno.EINVAL)
        if path == "/":
            return ROOT_INO
        # The drive indexes validated paths and swaps the index under the
        # same lock held by this callback. Only bypass the component walk on
        # an exact hit. Misses need NFC matching and precise path errors.
        ino = self.fs.paths.get(path[1:])
        if ino is not None and not self.fs.closed:
            return ino
        ino = ROOT_INO
        for part in astra_path(path):
            ino = self.fs.lookup(ino, part)
        return ino

    def _parent(self, path):
        parts = astra_path(path)
        if path in self.requests.aliases:
            fail(errno.EBUSY)
        if local_name(path):
            # Mac-only Finder sidecars are ephemeral. Linux fsync promises
            # local durability for every file it allows the caller to create.
            fail(errno.EACCES)
        return self._lookup(path.rpartition("/")[0] or "/"), parts[-1]

    def _handle(self, ino, flags):
        fh = next(self.ids)
        self.handles[fh] = Handle(ino, flags)
        self.opens[ino] += 1
        return fh

    def _backend(self, ino):
        return self.unlinked if ino in self.unlinked else self.fs

    def _retain(self, ino):
        if ino is not None and self.opens[ino] and self.fs.nodes[ino].kind == "file":
            return self.unlinked.retain(ino)
        return contextlib.nullcontext()

    @locked
    def getattr(self, path, fh=None):
        request = self.requests
        if (request.opcode in (request.RENAME, request.RENAME2) and path
                and path.rpartition("/")[2].startswith(".fuse_hidden")):
            request.probe = path
        ino = None
        if not fh and path and request.opcode in (request.GETATTR, request.STATX):
            ino = request.aliases.get(path)
        if ino is None:
            ino = self._lookup(path, fh)
        row = self._backend(ino).getattr(ino)
        directory = row["kind"] == "dir"
        mode = row["mode"] | FILE_TYPES[row["kind"]]
        # Permit mkdir for the exact grant root. Every mutation still
        # checks its full path against the grant.
        if (directory and self.fs.writable and self.fs.scope
                and self.fs.nodes[ino].path == self.fs.scope.rpartition("/")[0]):
            mode |= stat.S_IWUSR
        size, ns = row["size"], row["mtime"]
        return {
            "st_ino": ino, "st_mode": mode, "st_uid": os.getuid(), "st_gid": os.getgid(),
            "st_nlink": 2 if directory else int(ino not in self.unlinked),
            "st_size": size, "st_blksize": PAGE,
            "st_blocks": (size + 511) // 512, "st_atime": ns, "st_mtime": ns, "st_ctime": ns,
        }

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
    def dirents(self, path, fh):
        # Snapshot the type and inode with each name. scandir can classify
        # children without a second lookup, even for dangling symlinks.
        ino = self._lookup(path, fh)
        children = self.fs.readdir(ino)
        parent = self.fs.paths[self.fs.nodes[ino].path.rpartition("/")[0]]
        items = [(".", stat.S_IFDIR, ino), ("..", stat.S_IFDIR, parent)]
        for name, child in children:
            items.append((name, FILE_TYPES[self.fs.nodes[child].kind], child))
        return items

    @locked
    def readlink(self, path):
        return self.fs.readlink(self._lookup(path))

    @locked
    def symlink(self, target, source):
        # mfusepy calls symlink(new_path, link_text). Only the new path is
        # resolved here. The shared engine validates the literal target.
        parent, name = self._parent(target)
        self.fs.drain()
        self.fs.symlink(parent, name, source)
        return 0

    @locked
    def open(self, path, flags):
        ino = self._lookup(path)
        kind = self.fs.getattr(ino)["kind"]
        if kind != "file":
            fail(errno.ELOOP if kind == "link" else errno.EISDIR)
        if flags & os.O_ACCMODE:
            self.fs._check(self.fs.nodes[ino].path)
        elif flags & os.O_TRUNC:
            fail(errno.EBADF)
        if flags & os.O_TRUNC:
            self.fs.setattr(ino, size=0)
        return self._handle(ino, flags)

    @locked
    def create(self, path, mode, flags=os.O_RDWR):
        if flags & os.O_TRUNC and flags & os.O_ACCMODE == os.O_RDONLY:
            fail(errno.EBADF)
        ino = self.fs.create(*self._parent(path), mode, exclusive=True)
        return self._handle(ino, flags)

    @locked
    def read(self, path, size, offset, fh):
        ino = self._lookup(path, fh)
        if self.handles[fh].flags & os.O_ACCMODE == os.O_WRONLY:
            fail(errno.EBADF)
        return self._backend(ino).read(ino, offset, size)

    @locked
    def write(self, path, data, offset, fh, *, append=None):
        ino = self._lookup(path, fh)
        handle = self.handles[fh]
        if handle.flags & os.O_ACCMODE == os.O_RDONLY:
            fail(errno.EBADF)
        if append is None:
            append = bool(handle.flags & os.O_APPEND)
        backend = self._backend(ino)
        if append:
            offset = backend.getattr(ino)["size"]
        sync = bool(handle.flags & (os.O_SYNC | os.O_DSYNC))
        return backend.write(ino, offset, data, sync=sync)

    @locked
    def truncate(self, path, length, fh=None):
        ino = self._lookup(path, fh)
        if fh and self.handles[fh].flags & os.O_ACCMODE == os.O_RDONLY:
            fail(errno.EBADF)
        self._backend(ino).setattr(ino, size=length)
        return 0

    @locked
    def chmod(self, path, mode, fh=None):
        ino = self._lookup(path, fh)
        self._backend(ino).setattr(ino, mode=mode)
        return 0

    @locked
    def utimens(self, path, times=None, fh=None):
        mtime = times[1] if times else time.time_ns()
        if not -(1 << 63) <= mtime < (1 << 63):
            fail(errno.EOVERFLOW)
        ino = self._lookup(path, fh)
        self._backend(ino).setattr(ino, mtime=mtime)
        return 0

    @locked
    def fsync(self, path, datasync, fh):
        ino = self._lookup(path, fh)
        self._backend(ino).fsync(ino)
        return 0

    fsyncdir = fsync

    @locked
    def flush(self, path, fh):
        # FUSE can flush a duplicated descriptor several times. Only flush
        # reports a close error to the caller, and the handle stays usable.
        handle = self.handles.get(fh)
        if handle is None:
            fail(errno.EBADF)
        if handle.ino in self.unlinked:
            self.unlinked.fsync(handle.ino)
        else:
            self.fs.drain(handle.ino)
        return 0

    @locked
    def release(self, path, fh):
        handle = self.handles.pop(fh, None)
        if handle is None:
            fail(errno.EBADF)
        ino = handle.ino
        self.opens[ino] -= 1
        if not self.opens[ino]:
            del self.opens[ino]
            if ino in self.unlinked:
                self.unlinked.release(ino)
                return 0
        if ino not in self.unlinked:
            self.fs.drain(ino)
        return 0

    releasedir = release

    @locked
    def mkdir(self, path, mode):
        self.fs.create(*self._parent(path), mode, directory=True)
        return 0

    @locked
    def unlink(self, path):
        request = self.requests
        if request.opcode in (request.RELEASE, request.DESTROY):
            # libfuse removes its own temporary name after final release.
            request.aliases.pop(path, None)
            return 0
        target = self._parent(path)
        with self._retain(self.fs.lookup(*target)):
            self.fs.remove(*target)
        return 0

    @locked
    def rmdir(self, path):
        self.fs.remove(*self._parent(path), directory=True)
        return 0

    @locked
    def rename(self, old, new, flags=0):
        request = self.requests
        if request.opcode == request.UNLINK or request.probe and new == request.probe:
            # A hide during rename-over is only a routing alias. The real
            # rename follows in this same request and must remain atomic.
            request.probe = None
            ino = self._lookup(old)
            if request.opcode == request.UNLINK:
                self.unlink(old)
            request.aliases[new] = ino
            return 0
        if flags not in (0, 1):  # Linux RENAME_NOREPLACE
            fail(errno.EOPNOTSUPP)
        source, dest = self._parent(old), self._parent(new)
        ino = self.fs.lookup(*source)
        try:
            target = self.fs.lookup(*dest)
        except FileNotFoundError:
            target = None
        if flags and target is not None:
            fail(errno.EEXIST)
        with self._retain(target if target != ino else None):
            self.fs.rename(*source, *dest)
        for alias in list(request.aliases):
            if alias.startswith(old + "/"):
                request.aliases[new + alias[len(old):]] = request.aliases.pop(alias)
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

    directories = {}
    # Only live workspaces have an inode index and request observer. A
    # fixed-image adapter also uses this bridge for kernel comparisons.
    request = getattr(ops, "requests", None)

    class Linux(mfusepy.FUSE):
        # mfusepy 3.2 otherwise drops renameat2 flags and some file handles.
        truncate_fuse_3 = mfusepy.FUSE.ftruncate

        def getattr_fuse_3(self, path, buf, fip):
            fh = fip.contents.fh if fip else None
            name = path.decode(self.encoding, self.errors) if path is not None else None
            if (request is not None and not fip and name and name.startswith("/") and not request.aliases
                    and request.opcode not in (request.RENAME, request.RENAME2)):
                # Linux checks every ancestor with zero attribute timeouts.
                # Reuse only the packed struct, after resolving the exact path
                # and checking every variable directory field under the lock.
                fs = ops.fs
                with fs.lock:
                    node = fs.nodes.get(fs.paths.get(name[1:]))
                    if node is not None and node.kind == "dir" and not fs.closed:
                        key = (node.ino, node.path, node.mode, node.size, node.mtime,
                               fs.writable, fs.scope, os.getuid(), os.getgid())
                        saved = directories.get(key)
                        if saved is None:
                            if len(directories) >= 64:
                                directories.clear()
                            saved = mfusepy.c_stat()
                            self.fill_stat(saved, ops.getattr(name))
                            directories[key] = saved
                        buf[0] = saved
                        return 0
            row = ops.getattr(name, fh)
            ctypes.memset(buf, 0, ctypes.sizeof(mfusepy.c_stat))
            self.fill_stat(buf.contents, row)
            return 0

        @staticmethod
        def fill_stat(st, row):
            st.st_mode = row["st_mode"]
            st.st_ino = row["st_ino"]
            st.st_nlink = row["st_nlink"]
            st.st_uid = row["st_uid"]
            st.st_gid = row["st_gid"]
            st.st_size = row["st_size"]
            st.st_blksize = row["st_blksize"]
            st.st_blocks = row["st_blocks"]
            # All three clocks reflect the same revision. Split it once.
            stamp = st.st_mtimespec
            stamp.tv_sec, stamp.tv_nsec = divmod(int(row["st_mtime"]), 10**9)
            st.st_atimespec = st.st_ctimespec = stamp

        def readdir_fuse_3(self, path, buf, filler, offset, fip, flags):
            # Zero offsets let libfuse handle partial buffers. Without
            # FUSE_FILL_DIR_PLUS only d_type and d_ino are consumed.
            name = path.decode(self.encoding, self.errors) if path is not None else None
            st = mfusepy.c_stat()
            for child, mode, ino in ops.dirents(name, fip.contents.fh):
                st.st_mode, st.st_ino = mode, ino
                if filler(buf, child.encode(self.encoding, self.errors), st, 0, 0):
                    break
            return 0

        def rename_fuse_3(self, old, new, flags):
            return ops.rename(os.fsdecode(old), os.fsdecode(new), flags)

        def create(self, path, mode, fip):
            fi = fip.contents
            fi.fh = ops.create(os.fsdecode(path), mode, fi.flags)
            return 0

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

    # Only a commit has an immutable namespace. Even a read-only branch
    # must revalidate every lookup so a peer's changes appear after refresh.
    ttl = 60 if not ops.fs.writable and getattr(ops.fs, "pinned", False) else 0
    # Fall back to hard_remove on older libfuse without request observation.
    Linux(
        ops, str(point), fsname="astra", foreground=True, nothreads=True,
        use_ino=True, hard_remove=True, default_permissions=True, ro=not ops.fs.writable,
        nosuid=True, nodev=True, noexec=True, direct_io=True,
        attr_timeout=ttl, entry_timeout=ttl, negative_timeout=ttl,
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
    pin = getattr(args, "pin", None)
    preload = getattr(args, "preload_small", False)
    gateway = PreloadGateway if preload else astra.Gateway
    ref = astra.commit(pin) if pin is not None else astra.branch(args.branch)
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
        contextlib.closing(gateway(os.getenv("ASTRA_URL"), token)) as api,
    ):
        astra.require(
            api.token_stat.st_nlink == 1 and stat.S_IMODE(api.token_stat.st_mode) in (0o400, 0o600),
            "use a single-link token file with mode 0400 or 0600",
        )
        # A read-only session cannot consume or publish a writable session's journal.
        root = private_folder(state / "ReadOnly") if args.read_only else state
        folder = journal_folder(root, api, ref, False)
        fs = FileSystem(api, ref, folder, writable=not args.read_only)
        sync = Sync(fs)

        def ready():
            sync.thread.start()
            branch = None if fs.pinned else ref
            print(json.dumps(dict(fs.status(), mountpoint=str(point), branch=branch)), flush=True)

        try:
            astra.require(fs.writable or args.read_only, "no write grant, use --read-only")
            if preload:
                api.preload(fs)
            validate()
            with contextlib.closing(Operations(fs, ready)) as ops:
                serve(ops, point)
        finally:
            try:
                # Commit locally even if the publisher is stuck in a request.
                fs.drain()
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
    source = parser.add_mutually_exclusive_group()
    source.add_argument("-b", "--branch", default=os.getenv("ASTRA_BRANCH", "main"))
    source.add_argument("--pin", metavar="COMMIT",
                        help="mount an immutable commit with --read-only, without following updates")
    parser.add_argument(
        "--state-dir", type=Path, default=os.getenv("ASTRA_MOUNT_STATE_DIR") or default,
        help="private journal directory outside the mountpoint",
    )
    parser.add_argument("--read-only", action="store_true", help="disable writes and follow updates unless pinned")
    parser.add_argument("--preload-small", action="store_true",
                        help="preload up to 1 MiB from a batch-enabled gateway (requires --read-only --pin)")
    args = parser.parse_args(argv)
    if args.preload_small and not (args.read_only and astra.COMMIT.fullmatch(args.pin or "")):
        parser.error("--preload-small requires --read-only and --pin with a full commit ID")
    if args.pin is not None and not args.read_only:
        parser.error("--pin requires --read-only")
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
