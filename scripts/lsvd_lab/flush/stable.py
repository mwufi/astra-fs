"""Linux-only lab adapter for LSVD file objects. Uses no global sync operation."""

import argparse
import ctypes
import errno
import json
import os
import stat
import struct
from pathlib import Path
from time import monotonic_ns as clock

from probes import require

# Linux UAPI. Watch only the flat object directory in one disposable image.
IN_MODIFY, IN_MOVED_TO, IN_CREATE = 0x2, 0x80, 0x100
IN_MOVED_FROM, IN_DELETE, IN_DELETE_SELF, IN_MOVE_SELF = 0x40, 0x200, 0x400, 0x800
CHANGED = IN_MODIFY | IN_MOVED_TO | IN_CREATE
MASK = CHANGED | IN_MOVED_FROM | IN_DELETE | IN_DELETE_SELF | IN_MOVE_SELF
HEADER = struct.Struct("=iIII")


def names(events, expected):
    pos = 0
    while pos < len(events):
        wd, flags, _, length = HEADER.unpack_from(events, pos)
        pos += HEADER.size
        if (
            wd != expected
            or not (flags & CHANGED)
            or flags & ~CHANGED
            or not length
            or pos + length > len(events)
        ):
            raise OSError(errno.EIO, "unexpected or lost LSVD file event")
        name = os.fsdecode(events[pos : pos + length].split(b"\0", 1)[0])
        if name in ("", ".", "..") or "/" in name:
            raise OSError(errno.EIO, "unsafe LSVD file event")
        yield name
        pos += length


def file_sync(directory, name):
    fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError(errno.EIO, "unexpected backing inode")
        os.fsync(fd)
    finally:
        os.close(fd)


def publish(flush, group, dir_fd):
    """Drain LSVD first. A file or directory error prevents a successful return."""
    start = clock()
    flush()
    flushed = clock()
    objects = sorted(group())
    if not objects:
        raise OSError(errno.EIO, "dirty LSVD flush produced no object")
    discovered = clock()
    for obj in objects:
        file_sync(dir_fd, obj)
    synced = clock()
    os.fsync(dir_fd)
    complete = clock()
    return dict(
        names=objects,
        rbd_flush_ns=flushed - start,
        tracking_ns=discovered - flushed,
        object_sync_ns=synced - discovered,
        directory_sync_ns=complete - synced,
    )


class Changes:
    def __init__(self, folder):
        libc = ctypes.CDLL(None, use_errno=True)
        self.parent = os.open(folder, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
        self.notify = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
        if self.notify < 0:
            err = ctypes.get_errno()
            os.close(self.parent)
            raise OSError(err, "inotify init")
        self.watch = libc.inotify_add_watch(self.notify, os.fsencode(folder), MASK)
        if self.watch < 0:
            err = ctypes.get_errno()
            self.close()
            raise OSError(err, "inotify add")

    def close(self):
        os.close(self.notify)
        os.close(self.parent)

    def drain(self):
        found = set()
        while True:
            try:
                block = os.read(self.notify, 65536)
            except BlockingIOError:
                return found
            if not block:
                raise OSError(errno.EIO, "inotify EOF")
            found.update(names(block, self.watch))

    def complete(self, flush):
        return publish(flush, self.drain, self.parent)


def serve(args):
    import layer_driver

    records = []
    changes = Changes(args.home / "objects")

    class Stable(layer_driver.SyncDisk):
        def fsync(self, path, datasync, fh):
            if not self.dirty:
                raise OSError(errno.EIO, "lab expects one dirty handle per sync")
            records.append(changes.complete(self.volume.flush))
            self.dirty = False
            return 0

    layer_driver.SyncDisk = Stable
    try:
        require(layer_driver.run(args) == 0, "unclean stable adapter exit")
    finally:
        changes.close()
    (args.home / "receipt.json").write_text(json.dumps(records))


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["serve"])
    parser.add_argument("engine", choices=["lsvd"])
    for field in ("home", "source", "library"):
        parser.add_argument(field, type=Path)
    serve(parser.parse_args())
