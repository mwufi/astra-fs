"""Foreground, single-threaded Linux mount of a pinned snapshot.

File and directory fsync checkpoint the namespace and all linked local data.
A later write copies a frozen inode before changing it. Only clean unmount
publishes to the branch. A crash can lose changes since the last checkpoint.
"""

import errno
import itertools
import os
import stat
import time
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path

from .journal import Checkpoints, copy_prefix, exclusive, local_file, recovery as recovery
from .layout import check_target


def _fail(code):
    raise OSError(code, os.strerror(code))


def _check_path_size(relative):
    # Repeated openat calls can exceed PATH_MAX even though each call succeeds.
    # Never acknowledge a writable tree that Blood cannot seal.
    try:
        raw = relative.encode("utf-8")
    except UnicodeEncodeError:
        _fail(errno.EILSEQ)
    if len(raw) > 4095 or any(len(part) > 255 for part in raw.split(b"/")):
        _fail(errno.ENAMETOOLONG)


def _check_move(node, destination):
    # A shorter path can turn a previously confined relative link into an escape.
    todo = [(node, destination[1:])]
    while todo:
        current, path = todo.pop()
        if current.attrs["kind"] == "link":
            try:
                check_target(current.attrs["target"], path)
            except ValueError:
                _fail(errno.EINVAL)
        if current.children:
            for name, child in current.children.items():
                new = path + "/" + name
                if len(new.encode("utf-8")) > 4095:
                    _fail(errno.ENAMETOOLONG)
                if child.children or child.attrs["kind"] == "link":
                    todo.append((child, new))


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


class Overlay:
    """The FUSE operations can also be exercised without the kernel module."""

    use_ns = True
    # Use handles for open files even after unlink. Otherwise libfuse moves
    # them to .fuse_hidden* names that would leak into a checkpoint.
    flag_nopath = True
    flag_nullpath_ok = True

    def __init__(self, snapshot, spool: Path | None = None):
        self.snapshot = snapshot
        self.spool = spool
        self.ids = itertools.count(1)
        self.handles = {}
        nodes = {key: self._node(attrs.copy(), key) for key, attrs in snapshot.entries.items()}
        self.root = nodes[""]
        for key, node in nodes.items():
            if key:
                if spool is not None:
                    _check_path_size(key)
                parent, _, name = key.rpartition("/")
                nodes[parent].as_dir()[name] = node
                nodes[parent].subdirs += node.children is not None
        self.checkpoints = Checkpoints(spool) if spool is not None else None
        self.needs_checkpoint = True

    def _discard_if_unused(self, node):
        if not node.linked and not node.opens and node.local:
            if node.local not in self.checkpoints.frozen:
                node.local.unlink(missing_ok=True)

    def _node(self, attrs, source=None, *, path=None):
        if attrs["kind"] == "link":
            try:
                check_target(attrs["target"], source if path is None else path)
                if self.spool is not None and len(attrs["target"].encode("utf-8")) > 4095:
                    _fail(errno.ENAMETOOLONG)
            except ValueError:
                _fail(errno.EINVAL)
        children = {} if attrs["kind"] == "dir" else None
        return _Node(next(self.ids), attrs, source, children)

    def _mutating(self):
        if self.spool is None:
            _fail(errno.EROFS)
        self.needs_checkpoint = True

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
        self._mutating()
        parent, _, name = path.rpartition("/")
        if not path.startswith("/") or name in ("", ".", "..") or "\0" in name:
            _fail(errno.EINVAL)
        _check_path_size(path[1:])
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
        self._mutating()
        if node.local is not None and node.local not in self.checkpoints.frozen:
            if keep is not None:
                with local_file(node.local, "r+b") as stream:
                    stream.truncate(keep)
            return
        size = node.attrs["size"]
        wanted = size if keep is None else min(keep, size)
        local = self.spool / f"inode-{next(self.ids)}"
        stream = local_file(local, "xb")
        try:
            with stream:
                pos = copy_prefix(node.local, stream, wanted) if node.local else 0
                while pos < wanted:
                    data = self._read_node(node, pos, min(1 << 20, wanted - pos))
                    if not data or len(data) > wanted - pos:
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
        node = self._node(dict(kind=kind, mode=mode & 0o777, mtime=now, **extra), path=path[1:])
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
            self._mutating()
        node = self._lookup(path).as_file()
        if flags & os.O_TRUNC:
            self.truncate(path, 0)
        return self._handle(node, flags)

    def read(self, path, size, offset, fh):
        return self._read_node(self._lookup(path, fh).as_file(), offset, size)

    def _read_node(self, node, offset, size):
        if node.local is None:
            return self.snapshot.read(node.source, offset, size)
        with local_file(node.local, "rb") as stream:
            return os.pread(stream.fileno(), size, offset)

    def write(self, path, data, offset, fh):
        self._mutating()
        node = self._lookup(path, fh).as_file()
        flags = self.handles[fh][1]
        if flags & os.O_ACCMODE == os.O_RDONLY:
            _fail(errno.EBADF)
        if flags & os.O_APPEND:
            offset = node.attrs["size"]
        if not data:
            return 0
        self._copy_up(node)
        with local_file(node.local, "r+b") as stream:
            count = os.pwrite(stream.fileno(), data, offset)
        node.attrs.update(size=max(node.attrs["size"], offset + count), mtime=time.time_ns())
        return count

    def truncate(self, path, length, fh=None):
        self._mutating()
        if length < 0:
            _fail(errno.EINVAL)
        node = self._lookup(path, fh).as_file()
        self._copy_up(node, length)
        node.attrs.update(size=length, mtime=time.time_ns())
        return 0

    def chmod(self, path, mode, fh=None):
        self._mutating()
        self._lookup(path, fh).attrs["mode"] = mode & 0o777
        return 0

    def utimens(self, path, times=None, fh=None):
        self._mutating()
        node = self._lookup(path, fh)
        mtime = times[1] if times else time.time_ns()
        if not -(1 << 63) <= mtime < (1 << 63):
            _fail(errno.EOVERFLOW)
        node.attrs["mtime"] = mtime
        return 0

    def release(self, path, fh):
        node, _ = self.handles.pop(fh)
        node.opens -= 1
        self._discard_if_unused(node)
        return 0

    releasedir = release

    def fsync(self, path, datasync, fh):
        self._lookup(path, fh)
        if self.checkpoints is not None and self.needs_checkpoint:
            self._checkpoint()
        return 0

    fsyncdir = fsync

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
        self._discard_if_unused(node)
        return 0

    def unlink(self, path):
        return self._remove(path, False)

    def rmdir(self, path):
        return self._remove(path, True)

    def rename(self, old, new, flags=0):
        # Linux RENAME_NOREPLACE=1, RENAME_EXCHANGE=2. No whiteouts.
        if flags not in (0, 1, 2):
            _fail(errno.EINVAL)
        src, name = self._parent(old)
        node = self._lookup(old)
        if new.startswith(old + "/") or (flags == 2 and old.startswith(new + "/")):
            _fail(errno.EINVAL)
        dst, other = self._parent(new)
        victim = dst.children.get(other)
        _check_move(node, new)
        if flags == 2:
            if victim is None:
                _fail(errno.ENOENT)
            _check_move(victim, old)
            src.children[name], dst.children[other] = victim, node
            delta = int(victim.children is not None) - int(node.children is not None)
            src.subdirs += delta
            dst.subdirs -= delta
            src.attrs["mtime"] = dst.attrs["mtime"] = time.time_ns()
            return 0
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

    def _checkpoint(self, *, final=False):
        """The single-threaded event loop cannot mutate a tree mid-checkpoint."""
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
        opened = {node.local for node, _ in self.handles.values() if node.local is not None}
        self.checkpoints.save(self.snapshot.id, entries, dirty, opened, final=final)
        self.needs_checkpoint = False
        return entries, dirty

    def finish(self, publish):
        entries, dirty = self._checkpoint(final=True)
        publish(entries, dirty)
        self.checkpoints.published()


def _serve(ops, mountpoint):
    # On hosts with both ABIs mfusepy otherwise prefers FUSE 2, whose rename
    # callback cannot preserve the kernel's renameat2 flags.
    os.environ.setdefault("FUSE_LIBRARY_NAME", "fuse3")
    try:
        from mfusepy import FUSE
    except (ImportError, OSError) as exc:
        raise RuntimeError("mount needs Linux FUSE3 and mfusepy>=3.2,<4") from exc

    class LinuxFUSE(FUSE):
        # mfusepy 3.2 drops renameat2 flags and some open-file handles.
        def rename_fuse_3(self, old, new, flags):
            return ops.rename(os.fsdecode(old), os.fsdecode(new), flags)

        def write(self, path, buf, size, offset, fip):
            # F_SETFL can change O_APPEND without reopening the handle.
            # Keep the access mode from open and use this request's append flag.
            fh = fip.contents.fh
            if fh in ops.handles:
                node, flags = ops.handles[fh]
                flags = (flags & ~os.O_APPEND) | (fip.contents.flags & os.O_APPEND)
                ops.handles[fh] = node, flags
            return super().write(path, buf, size, offset, fip)

        def truncate_fuse_3(self, path, length, fip):
            return self.ftruncate(path, length, fip)

        def chmod_fuse_3(self, path, mode, fip):
            if fip:
                return ops.chmod(None, mode, fip.contents.fh)
            return super().chmod_fuse_3(path, mode, fip)

        def utimens_fuse_3(self, path, buf, fip=None):
            # Compare the Linux sentinels before combining seconds and
            # nanoseconds. Both constants are also valid full timestamps.
            times = None
            if buf:
                ns = buf[1].tv_nsec
                if ns == (1 << 30) - 2:  # UTIME_OMIT
                    return 0
                if ns != (1 << 30) - 1:  # UTIME_NOW
                    times = (None, buf[1].tv_sec * 10**9 + ns)
            name = None if path is None else os.fsdecode(path)
            return ops.utimens(name, times, fip.contents.fh if fip else None)

        utimens_fuse_2 = utimens_fuse_3

    LinuxFUSE(
        ops,
        str(mountpoint),
        foreground=True,
        nothreads=True,
        default_permissions=True,
        hard_remove=True,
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
        with exclusive(local) if local is not None else nullcontext():
            _serve(ops, destination)
            if publish is not None:
                ops.finish(publish)
    except BaseException:
        if local is not None and local.is_dir() and not any(local.iterdir()):
            local.rmdir()
        raise
