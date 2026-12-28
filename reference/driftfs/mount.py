"""Foreground, single-threaded Linux mount of a pinned snapshot.

Only the first mutation of a file copies its bytes to the private local spool.
O_TRUNC avoids this download. fsync covers local file data only. The namespace
is held in RAM until unmount; a crash before then can lose work. The pending
manifest is useful if the final publish fails, not a journal for live writes.
"""

import errno
import itertools
import json
import os
import stat
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .layout import check_target


def _fail(code):
    raise OSError(code, os.strerror(code))


def _local_file(path, mode):
    def opener(name, flags):
        fd = os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            os.close(fd)
            _fail(errno.EIO)
        return fd

    return open(path, mode, opener=opener)


@dataclass(slots=True)
class _Node:
    ino: int
    attrs: dict
    source: str | None
    children: dict | None = None
    local: Path | None = None
    linked: bool = True
    opens: int = 0
    subdirs: int = 0

    def as_dir(self):
        if self.children is None:
            _fail(errno.ENOTDIR)
        return self.children

    def as_file(self):
        if self.children is not None:
            _fail(errno.EISDIR)
        if self.attrs["kind"] != "file":
            _fail(errno.ELOOP)
        return self

    def discard_if_unused(self):
        if not self.linked and not self.opens and self.local:
            self.local.unlink(missing_ok=True)


class Overlay:
    """The FUSE operations can also be exercised without the kernel module."""

    use_ns = True

    def __init__(self, snapshot, spool: Path | None = None):
        self.snapshot = snapshot
        self.spool = spool
        self.ids = itertools.count(1)
        self.handles = {}
        nodes = {key: self._node(attrs.copy(), key) for key, attrs in snapshot.entries.items()}
        self.root = nodes[""]
        for key, node in nodes.items():
            if key:
                parent, _, name = key.rpartition("/")
                nodes[parent].as_dir()[name] = node
                nodes[parent].subdirs += node.children is not None
        if spool is not None:
            spool.mkdir(mode=0o700, exist_ok=False)

    def _node(self, attrs, source=None):
        if attrs["kind"] == "link":
            try:
                check_target(attrs["target"])
            except ValueError:
                _fail(errno.EINVAL)
        children = {} if attrs["kind"] == "dir" else None
        return _Node(next(self.ids), attrs, source, children)

    def _writable(self):
        if self.spool is None:
            _fail(errno.EROFS)

    def _lookup(self, path, fh=None):
        if fh:
            if fh not in self.handles:
                _fail(errno.EBADF)
            return self.handles[fh][0]
        node = self.root
        if path != "/":
            for name in path.removeprefix("/").split("/"):
                node = node.as_dir().get(name)
                if node is None:
                    _fail(errno.ENOENT)
        return node

    def _parent(self, path):
        self._writable()
        parent, _, name = path.rpartition("/")
        if not path.startswith("/") or name in ("", ".", "..") or "\0" in name:
            _fail(errno.EINVAL)
        if len(os.fsencode(name)) > 255:
            _fail(errno.ENAMETOOLONG)
        node = self._lookup(parent or "/")
        node.as_dir()
        return node, name

    def _handle(self, node, flags):
        fh = next(self.ids)
        self.handles[fh] = (node, flags)
        node.opens += 1
        return fh

    def getattr(self, path, fh=None):
        node = self._lookup(path, fh)
        attrs = node.attrs
        kind = attrs["kind"]
        mode = {"dir": stat.S_IFDIR, "file": stat.S_IFREG, "link": stat.S_IFLNK}[kind]
        size = (
            attrs["size"]
            if kind == "file"
            else (len(os.fsencode(attrs["target"])) if kind == "link" else 4096)
        )
        mtime = attrs["mtime"]
        return dict(
            st_ino=node.ino,
            st_mode=mode | (attrs["mode"] & 0o777),
            st_nlink=(2 + node.subdirs if kind == "dir" else 1) if node.linked else 0,
            st_size=size,
            st_uid=os.getuid(),
            st_gid=os.getgid(),
            st_mtime=mtime,
            st_ctime=mtime,
            st_atime=mtime,
            st_blksize=4096,
            st_blocks=(size + 511) // 512,
        )

    def statfs(self, path):
        stats = os.statvfs(self.spool or "/")
        return {
            key: getattr(stats, key)
            for key in (
                "f_bsize",
                "f_frsize",
                "f_blocks",
                "f_bfree",
                "f_bavail",
                "f_files",
                "f_ffree",
                "f_favail",
                "f_namemax",
            )
        }

    def opendir(self, path):
        node = self._lookup(path)
        node.as_dir()
        return self._handle(node, os.O_RDONLY)

    def readdir(self, path, fh):
        return [".", "..", *self._lookup(path, fh).as_dir()]

    def readlink(self, path):
        attrs = self._lookup(path).attrs
        if attrs["kind"] != "link":
            _fail(errno.EINVAL)
        return attrs["target"]

    def _copy_up(self, node, keep=None):
        """Attach a local inode only after the required prefix is complete."""
        self._writable()
        if node.local is not None:
            if keep is not None:
                with _local_file(node.local, "r+b") as stream:
                    stream.truncate(keep)
            return
        size = node.attrs["size"]
        wanted = size if keep is None else min(keep, size)
        local = self.spool / f"inode-{node.ino}"
        stream = _local_file(local, "xb")
        try:
            with stream:
                pos = 0
                while pos < wanted:
                    data = self.snapshot.read(node.source, pos, min(1 << 20, wanted - pos))
                    if not data:
                        _fail(errno.EIO)
                    stream.write(data)
                    pos += len(data)
                if keep is not None:
                    stream.truncate(keep)
        except BaseException:
            local.unlink(missing_ok=True)
            raise
        node.local = local
        node.attrs["chunks"] = []

    def _add(self, path, kind, mode, **extra):
        parent, name = self._parent(path)
        if name in parent.children:
            _fail(errno.EEXIST)
        now = time.time_ns()
        node = self._node(dict(kind=kind, mode=mode & 0o777, mtime=now, **extra))
        if kind == "file":
            self._copy_up(node)
        parent.children[name] = node
        parent.subdirs += kind == "dir"
        parent.attrs["mtime"] = now
        return node

    def create(self, path, mode, fi=None):
        node = self._add(path, "file", mode, size=0, chunks=[])
        return self._handle(node, os.O_RDWR if fi is None else fi)

    def mkdir(self, path, mode):
        self._add(path, "dir", mode)
        return 0

    def symlink(self, target, source):
        # mfusepy supplies the new link path first.
        self._add(target, "link", 0o777, target=source)
        return 0

    def open(self, path, flags):
        if flags & (os.O_ACCMODE | os.O_TRUNC):
            self._writable()
        node = self._lookup(path).as_file()
        if flags & os.O_TRUNC:
            self.truncate(path, 0)
        return self._handle(node, flags)

    def read(self, path, size, offset, fh):
        node = self._lookup(path, fh).as_file()
        if node.local is None:
            return self.snapshot.read(node.source, offset, size)
        with _local_file(node.local, "rb") as stream:
            return os.pread(stream.fileno(), size, offset)

    def write(self, path, data, offset, fh):
        self._writable()
        node = self._lookup(path, fh).as_file()
        flags = self.handles[fh][1]
        if flags & os.O_ACCMODE == os.O_RDONLY:
            _fail(errno.EBADF)
        if flags & os.O_APPEND:
            offset = node.attrs["size"]
        if not data:
            return 0
        self._copy_up(node)
        with _local_file(node.local, "r+b") as stream:
            count = os.pwrite(stream.fileno(), data, offset)
        node.attrs.update(size=max(node.attrs["size"], offset + count), mtime=time.time_ns())
        return count

    def truncate(self, path, length, fh=None):
        self._writable()
        if length < 0:
            _fail(errno.EINVAL)
        node = self._lookup(path, fh).as_file()
        self._copy_up(node, length)
        node.attrs.update(size=length, mtime=time.time_ns())
        return 0

    def chmod(self, path, mode):
        self._writable()
        self._lookup(path).attrs["mode"] = mode & 0o777
        return 0

    def utimens(self, path, times=None):
        self._writable()
        node = self._lookup(path)
        mtime = times[1] if times else None
        if mtime != (1 << 30) - 2:  # Linux UTIME_OMIT
            if mtime is None or mtime == (1 << 30) - 1:  # UTIME_NOW
                mtime = time.time_ns()
            node.attrs["mtime"] = mtime
        return 0

    def release(self, path, fh):
        node, _ = self.handles.pop(fh)
        node.opens -= 1
        node.discard_if_unused()
        return 0

    releasedir = release

    def fsync(self, path, datasync, fh):
        node = self._lookup(path, fh)
        if node.local:
            with _local_file(node.local, "rb") as stream:
                os.fsync(stream.fileno())
        return 0

    def _remove(self, path, directory):
        parent, name = self._parent(path)
        node = self._lookup(path)
        if directory and node.as_dir():
            _fail(errno.ENOTEMPTY)
        if not directory and node.children is not None:
            _fail(errno.EISDIR)
        del parent.children[name]
        parent.subdirs -= directory
        parent.attrs["mtime"] = time.time_ns()
        node.linked = False
        node.discard_if_unused()
        return 0

    def unlink(self, path):
        return self._remove(path, False)

    def rmdir(self, path):
        return self._remove(path, True)

    def rename(self, old, new, flags=0):
        # Linux RENAME_NOREPLACE=1. Never silently perform EXCHANGE or WHITEOUT.
        if flags not in (0, 1):
            _fail(errno.EINVAL)
        src, name = self._parent(old)
        node = self._lookup(old)
        if new.startswith(old + "/"):
            _fail(errno.EINVAL)
        dst, other = self._parent(new)
        victim = dst.children.get(other)
        if victim is not None:
            if flags:
                _fail(errno.EEXIST)
            if node is victim:
                return 0
            self._remove(new, node.children is not None)
        dst.children[other] = src.children.pop(name)
        if node.children is not None:
            src.subdirs -= 1
            dst.subdirs += 1
        src.attrs["mtime"] = dst.attrs["mtime"] = time.time_ns()
        return 0

    def finish(self, publish):
        """Prepare a recoverable publication after a successful unmount."""
        entries, dirty = {}, {}
        todo = [("", self.root)]
        while todo:
            key, node = todo.pop()
            entries[key] = node.attrs
            if node.local is not None:
                dirty[key] = node.local
            if node.children:
                prefix = key + "/" if key else ""
                todo.extend((prefix + child, item) for child, item in node.children.items())
        pending = {
            "base": self.snapshot.id,
            "entries": entries,
            "dirty": {key: path.name for key, path in dirty.items()},
        }
        tmp = self.spool / "pending.tmp"
        with tmp.open("x", encoding="utf-8") as f:
            json.dump(pending, f, separators=(",", ":"))
            f.flush()
            os.fsync(f.fileno())
        tmp.rename(self.spool / "pending.json")
        publish(entries, dirty)
        # Do not recursively delete unexpected files in the supplied directory.
        for path in dirty.values():
            path.unlink(missing_ok=True)
        (self.spool / "pending.json").unlink()
        try:
            self.spool.rmdir()
        except OSError as exc:
            if exc.errno != errno.ENOTEMPTY:
                raise


def _serve(ops, mountpoint):
    try:
        from mfusepy import FUSE
    except (ImportError, OSError) as exc:
        raise RuntimeError("mount needs Linux FUSE3 and mfusepy>=3.2,<4") from exc

    class LinuxFUSE(FUSE):
        # mfusepy 3.2 drops renameat2 flags and ftruncate handles by default.
        def rename_fuse_3(self, old, new, flags):
            return ops.rename(os.fsdecode(old), os.fsdecode(new), flags)

        def truncate_fuse_3(self, path, length, fip):
            return self.ftruncate(path, length, fip)

    LinuxFUSE(
        ops,
        str(mountpoint),
        foreground=True,
        nothreads=True,
        default_permissions=True,
        use_ino=True,
        ro=ops.spool is None,
        fsname="driftfs",
        nosuid=True,
        nodev=True,
    )


def mount(snapshot, mountpoint: str, spool: str, publish: Callable | None) -> None:
    """Serve until clean unmount, then publish once. A null callback means read-only."""
    destination = Path(mountpoint).resolve(strict=True)
    if not destination.is_dir() or os.path.ismount(destination) or any(destination.iterdir()):
        raise ValueError("mountpoint must be an existing empty, unmounted directory")
    local = None
    if publish is not None:
        path = Path(spool)
        local = path.parent.resolve(strict=True) / path.name
        if local == destination or destination in local.parents:
            raise ValueError("spool must be outside the mountpoint")
    ops = Overlay(snapshot, local)
    try:
        _serve(ops, destination)
    except BaseException:
        if local is not None and not any(local.iterdir()):
            local.rmdir()
        raise
    if publish is not None:
        ops.finish(publish)
