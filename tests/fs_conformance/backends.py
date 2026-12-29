"""I/O adapters for generated, relative fixture paths only."""

from __future__ import annotations

import contextlib
import os
import stat
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests"))


def check(condition, message):
    if not condition:
        raise AssertionError(message)


class Native:
    def __init__(self, root):
        self.root = root

    def mkdir(self, path):
        (self.root / path).mkdir(mode=0o700)

    def create(self, path):
        flags = os.O_CREAT | os.O_EXCL | os.O_RDWR
        os.close(os.open(self.root / path, flags, 0o600))

    def rename(self, src, dest):
        os.replace(self.root / src, self.root / dest)

    def remove(self, path, directory=False):
        if directory:
            (self.root / path).rmdir()
        else:
            (self.root / path).unlink()

    def chmod(self, path, mode):
        os.chmod(self.root / path, mode)

    def settime(self, path, stamp):
        os.utime(self.root / path, ns=(stamp, stamp))

    def mtime(self, path):
        return (self.root / path).stat().st_mtime_ns

    @contextlib.contextmanager
    def handle(self, path):
        fd = os.open(self.root / path, os.O_RDWR)
        try:
            yield fd
        finally:
            os.close(fd)

    def append(self, path, data):
        with (self.root / path).open("ab", buffering=0) as stream:
            return stream.write(data)

    read = staticmethod(os.pread)
    write = staticmethod(os.pwrite)
    truncate = staticmethod(os.ftruncate)
    fsync = staticmethod(os.fsync)

    def entries(self, folder):
        for child in (self.root / folder).iterdir():
            info = child.lstat()
            mode = info.st_mode
            check(stat.S_ISDIR(mode) or stat.S_ISREG(mode), f"unexpected type at {child.name!r}")
            yield child.name, stat.S_ISDIR(mode), stat.S_IMODE(mode), info.st_size


class Drive:
    """Use public FileSystem operations. A retained inode is only a handle proxy."""

    def __init__(self, home, url):
        self.home = home
        self.url = url
        self.folder = home / "journal"
        self.fs = self.connect()

    def connect(self):
        import astra
        from filesystem import FileSystem

        token = (self.home / "keys/agent.token").read_text().strip()
        api = astra.Gateway.session(self.url, token)
        try:
            return FileSystem(api, "main", self.folder)
        except BaseException:
            api.close()
            raise

    def close(self):
        self.fs.close()

    def restart(self, *, publish=False):
        pending = self.fs.status()["pending"]
        if publish:
            for _ in range(pending):
                check(self.fs.synchronize(force=True), "publication stopped early")
            check(not self.fs.synchronize(force=True), "unexpected extra publication")
            pending = 0
            self.folder = Path(tempfile.mkdtemp(dir=self.home))
        self.check_queue(pending)
        self.close()
        self.fs = self.connect()
        self.check_queue(pending)

    def check_queue(self, expected):
        status = self.fs.status()
        check(status["pending"] == expected and status["conflicts"] == 0,
              f"expected {expected} pending and no conflicts, got {status}")

    def lookup(self, path):
        ino = 1
        for part in Path(path).parts:
            ino = self.fs.lookup(ino, part)
        return ino

    def child(self, path):
        parent, _, name = path.rpartition("/")
        return self.lookup(parent), name

    def mkdir(self, path):
        self.fs.create(*self.child(path), 0o700, directory=True)

    def create(self, path):
        self.fs.create(*self.child(path), 0o600, exclusive=True)

    def rename(self, src, dest):
        self.fs.rename(*self.child(src), *self.child(dest))

    def remove(self, path, directory=False):
        self.fs.remove(*self.child(path), directory=directory)

    def chmod(self, path, mode):
        self.fs.setattr(self.lookup(path), mode=mode)

    def settime(self, path, stamp):
        self.fs.setattr(self.lookup(path), mtime=stamp)

    def mtime(self, path):
        return self.fs.getattr(self.lookup(path))["mtime"]

    def handle(self, path):
        return contextlib.nullcontext(self.lookup(path))

    def append(self, path, data):
        ino = self.lookup(path)
        return self.fs.write(ino, self.fs.getattr(ino)["size"], data)

    def read(self, ino, count, offset):
        return self.fs.read(ino, offset, count)

    def write(self, ino, data, offset):
        return self.fs.write(ino, offset, data)

    def truncate(self, ino, size):
        self.fs.setattr(ino, size=size)

    def fsync(self, ino):
        self.fs.fsync(ino)

    def entries(self, folder):
        parent = self.lookup(folder)
        for name, ino in self.fs.readdir(parent):
            check(self.fs.lookup(parent, name) == ino, f"lookup disagrees for {name!r}")
            attrs = self.fs.getattr(ino)
            check(attrs["kind"] in ("dir", "file"), f"unexpected type at {name!r}")
            yield name, attrs["kind"] == "dir", attrs["mode"], attrs["size"]

    def link_status(self, symbolic):
        # FileSystem has no link callbacks. Submit real NFSv3 procedure bodies
        # to the shipping in-process dispatcher without creating a volume.
        from nfs import _Protocol, _XDR, _opaque, _u

        methods = ("symlink", "readlink") if symbolic else ("link",)
        for method in methods:
            check(not hasattr(self.fs, method), f"exercise new FileSystem.{method} callback directly")
        protocol = _Protocol(self.fs, True, self.home)
        target = _opaque(protocol.handle(self.lookup("doc")))
        destination = _opaque(protocol.handle(1)) + _opaque(b"alias")
        if symbolic:
            attrs = _u(0, 0, 0, 0, 0, 0)
            reply = protocol._dispatch(10, _XDR(destination + attrs + _opaque(b"doc")))
            readlink = protocol._dispatch(5, _XDR(target))
            check(_XDR(readlink).u() == 10004, "review changed NFS READLINK support")
        else:
            reply = protocol._dispatch(15, _XDR(target + destination))
        return _XDR(reply).u()


@contextlib.contextmanager
def pair(path):
    with tempfile.TemporaryDirectory(prefix="astra-oracle-") as scratch:
        oracle = Native(Path(scratch))
        if path is not None:
            with tempfile.TemporaryDirectory(prefix="astra-conformance-", dir=path) as child:
                yield oracle, Native(Path(child))
            return

        # Reuse the repository's loopback fixture, including temporary test
        # credentials and the Python reference store.
        from drive_contention import service

        with tempfile.TemporaryDirectory(prefix="astra-drive-") as tmp:
            home = Path(tmp).resolve()
            with service(home, [], None) as url, contextlib.closing(Drive(home, url)) as drive:
                yield oracle, drive
