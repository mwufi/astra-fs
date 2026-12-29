"""Exercise NFSv3 symlinks through real in-process RPCs against the Mac drive."""

from __future__ import annotations

import argparse
import io
import itertools
import os
import struct
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from backends import Drive, check
from drive_contention import service
from nfs import _Protocol
from reference.driftfs.repo import Repo

BINARY = None
TARGET = "files/動画".encode()
NF3LNK = 5


def words(*values):
    return struct.pack(f"!{len(values)}I", *values)


def opaque(data):
    return words(len(data)) + data + bytes(-len(data) % 4)


class Reply(io.BytesIO):
    """Decode the specific RFC 1813 fields used here independently of the server."""

    def uint(self):
        return struct.unpack("!I", self.read(4))[0]

    def opaque(self):
        size = self.uint()
        data = self.read(size)
        check(len(data) == size and self.read(-size % 4) == bytes(-size % 4), "bad XDR string")
        return data

    def post_attr(self):
        if self.uint():
            check(len(self.read(84)) == 84, "short fattr3")

    def wcc(self):
        if self.uint():
            check(len(self.read(24)) == 24, "short wcc_attr")
        self.post_attr()

    def done(self):
        check(not self.read(), "trailing NFS reply data")


class Client:
    def __init__(self, drive, writable=True):
        self.server = _Protocol(drive.fs, writable, drive.home)
        self.root = self.server.handle(1)
        self.ids = itertools.count(1)

    def call(self, proc, body, expected=(0,)):
        xid = next(self.ids)
        auth = words(0) + opaque(b"fixture") + words(os.getuid(), os.getgid(), 0)
        header = words(xid, 0, 2, 100003, 3, proc, 1) + opaque(auth) + words(0, 0)
        reply = Reply(self.server.request(header + body))
        check(reply.read(24) == words(xid, 1, 0, 0, 0, 0), f"RPC {proc} rejected")
        reply.status = reply.uint()
        check(reply.status in expected, f"NFS procedure {proc} expected {expected}, got {reply.status}")
        return reply

    def lookup(self, parent, name):
        reply = self.call(3, opaque(parent) + opaque(name))
        handle = reply.opaque()
        reply.post_attr()
        reply.post_attr()
        reply.done()
        return handle

    def walk(self, parent, path):
        for part in path.split(b"/"):
            parent = self.lookup(parent, part)
        return parent

    def readlink(self, handle):
        attrs = self.call(1, opaque(handle))
        check(attrs.uint() == NF3LNK, "GETATTR did not return NF3LNK")
        attrs.read(16)
        size = struct.unpack("!Q", attrs.read(8))[0]
        reply = self.call(5, opaque(handle))
        reply.post_attr()
        target = reply.opaque()
        reply.done()
        check(size == len(target), "symlink size must be the UTF-8 target length")
        return target

    def symlink(self, parent, name, target, expected=(0,)):
        body = opaque(parent) + opaque(name) + words(0, 0, 0, 0, 0, 0) + opaque(target)
        reply = self.call(10, body, expected)
        if reply.status == 0:
            created = reply.opaque() if reply.uint() else None
            reply.post_attr()
            found = self.lookup(parent, name)
            check(created is None or created == found, "SYMLINK and LOOKUP handles differ")
            check(self.readlink(found) == target, "created link changed its target")
        reply.wcc()
        reply.done()
        return reply.status

    def write(self, handle, data):
        body = opaque(handle) + words(0, 0, len(data), 2) + opaque(data)
        reply = self.call(7, body)
        reply.wcc()
        check(reply.read(8) == words(len(data), 2), "short or unstable WRITE")
        verifier = reply.read(8)
        reply.done()
        commit = self.call(21, opaque(handle) + words(0, 0, 0))
        commit.wcc()
        check(len(verifier) == 8 and commit.read(8) == verifier, "COMMIT changed verifier")
        commit.done()

    def read(self, handle):
        reply = self.call(6, opaque(handle) + words(0, 0, 64))
        reply.post_attr()
        count = reply.uint()
        check(reply.uint() == 1, "expected EOF on small fixture")
        data = reply.opaque()
        check(len(data) == count, "READ count mismatch")
        reply.done()
        return data


class LinkTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="astra-nfs-links-")
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name).resolve()
        self.fixture = home / "fixture"
        for parent, data in (("folder", b"base"), ("", b"root")):
            directory = self.fixture / parent / "files"
            directory.mkdir(parents=True)
            (directory / "動画").write_bytes(data)
        self.alias = self.fixture / "folder/alias"
        self.alias.symlink_to(TARGET.decode())
        (self.fixture / "folder/dangling").symlink_to("absent")
        modules = self.fixture / "node_modules"
        (modules / ".bin").mkdir(parents=True)
        (modules / "pkg/bin").mkdir(parents=True)
        (modules / "pkg/bin/tool").write_bytes(b"tool")

        # Seed the store before booting the gateway. Reading an existing link
        # must be testable independently of NFS and gateway creation support.
        self.repo = Repo(home / "objects")
        self.base = self.repo.push("main", self.fixture).id
        stack = ExitStack()
        self.addCleanup(stack.close)
        url = stack.enter_context(service(home, [], BINARY))
        self.drive = Drive(home, url)
        self.addCleanup(self.drive.close)
        self.connect()

    def connect(self):
        self.client = Client(self.drive)
        self.folder = self.client.lookup(self.client.root, b"folder")

    def test_imported_readlink(self):
        for name, target in ((b"alias", TARGET), (b"dangling", b"absent")):
            with self.subTest(name=name):
                handle = self.client.lookup(self.folder, name)
                self.assertEqual(self.client.readlink(handle), target)

    def test_regular_file_readlink_is_invalid(self):
        handle = self.client.lookup(self.client.lookup(self.folder, b"files"), "動画".encode())
        self.client.call(5, opaque(handle), (22,))

    def test_regular_write_control(self):
        handle = self.client.lookup(self.client.lookup(self.folder, b"files"), "動画".encode())
        self.assertEqual(self.client.read(handle), b"base")
        self.client.write(handle, b"edit")
        self.drive.restart(publish=True)
        self.connect()
        handle = self.client.lookup(self.client.lookup(self.folder, b"files"), "動画".encode())
        self.assertEqual(self.client.read(handle), b"edit")

    def test_client_write_through(self):
        alias = self.client.lookup(self.folder, b"alias")
        target = self.client.readlink(alias)
        self.assertEqual(target, TARGET)
        # The NFS client resolves the target from the containing directory.
        handle = self.client.walk(self.folder, target)
        self.client.write(handle, b"edit")
        self.alias.write_bytes(b"edit")
        for publish in (False, True):
            self.drive.restart(publish=publish)
            self.connect()
            link = self.client.lookup(self.folder, b"alias")
            self.assertEqual(self.client.readlink(link), TARGET)
            for path in ("folder/files/動画", "files/動画"):
                handle = self.client.walk(self.client.root, path.encode())
                self.assertEqual(self.client.read(handle), (self.fixture / path).read_bytes())

    def test_safe_creation(self):
        self.client.symlink(self.folder, b"created", TARGET)
        self.client.symlink(self.folder, b"created", b"different", (17,))
        self.drive.restart(publish=True)
        self.connect()
        handle = self.client.lookup(self.folder, b"created")
        self.assertEqual(self.client.readlink(handle), TARGET)
        self.assertEqual(self.repo.snapshot().entries["folder/created"]["target"], TARGET.decode())

    def test_contained_parent_links(self):
        for path, target in (("folder/parent", "../files/動画"),
                             ("node_modules/.bin/tool", "../pkg/bin/tool")):
            with self.subTest(path=path):
                local = self.fixture / path
                local.symlink_to(target)
                directory, name = path.encode().rsplit(b"/", 1)
                parent = self.client.walk(self.client.root, directory)
                self.client.symlink(parent, name, target.encode())
                self.drive.restart(publish=True)
                self.connect()
                parent = self.client.walk(self.client.root, directory)
                handle = self.client.lookup(parent, name)
                stored = self.client.readlink(handle)
                self.assertEqual(stored, target.encode())
                resolved = self.client.walk(parent, stored)
                self.assertEqual(self.client.read(resolved), local.read_bytes())

    def test_reject_unsafe_targets(self):
        for target in (b"", b"/absolute", b"../../outside", b"files/../../../outside",
                       b"files/../doc", b"bad\0target", b"\xff"):
            with self.subTest(target=target):
                self.client.symlink(self.folder, b"escape", target, (1, 13, 22))
                self.client.call(3, opaque(self.folder) + opaque(b"escape"), (2,))
                self.drive.check_queue(0)
                self.assertEqual(self.repo.head("main")[0], self.base)

    def test_read_only_denies_creation(self):
        client = Client(self.drive, writable=False)
        client.symlink(client.root, b"denied", TARGET, (30,))
        self.assertEqual(self.repo.head("main")[0], self.base)

    def test_fsinfo_advertises_symlinks(self):
        info = self.client.call(19, opaque(self.client.root))
        info.post_attr()
        info.read(44)  # Seven transfer sizes, maxfilesize and time_delta.
        self.assertTrue(info.uint() & 2, "FSF3_SYMLINK absent")
        info.done()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--bin", type=Path, help="trusted Linux Blood executable")
    options, rest = parser.parse_known_args()
    if options.bin:
        BINARY = options.bin.resolve(strict=True)
    unittest.main(argv=[sys.argv[0], *rest], verbosity=2)
