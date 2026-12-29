"""Exercise open file descriptions across local Linux namespace changes."""

import errno
import os
import stat
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
import test_astra_live as local
import test_astra_mount as gateway

PAGE = local.PAGE


class Handles(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ops = local.connect(Path(tmp.name).resolve())
        self.addCleanup(self.ops.fs.close)
        self.addCleanup(self.ops.close)

    def test_unlink_recreate_and_last_release(self):
        ops = self.ops
        writer = ops.create("/file", 0o640)
        reader = ops.open("/file", os.O_RDONLY)
        ops.write(None, b"unpublished", 0, writer)
        old = ops.getattr(None, reader)["st_ino"]
        ops.unlink("/file")
        with self.assertRaises(FileNotFoundError):
            ops.getattr("/file")
        self.assertFalse(ops.fs.status()["pending"])
        self.assertEqual(ops.getattr(None, reader)["st_nlink"], 0)
        scratch = ops.unlinked.scratch
        self.assertEqual(os.fstat(scratch.fileno()).st_nlink, 0)
        created = ops.create("/file", 0o600)
        self.assertNotEqual(ops.getattr("/file")["st_ino"], old)
        ops.write(None, b"next", 0, created)
        self.assertEqual(ops.read("/file", 20, 0, reader), b"unpublished")
        with self.assertRaises(OSError) as denied:
            ops.truncate(None, 0, reader)
        self.assertEqual(denied.exception.errno, errno.EBADF)
        ops.truncate(None, 2, writer)
        ops.truncate(None, 9, writer)
        ops.write(None, b"!", 8, writer)
        ops.chmod(None, 0o400, writer)
        ops.utimens(None, (None, 42), writer)
        self.assertEqual(ops.getattr(None, reader)["st_mtime"], 42)
        self.assertEqual(ops.getattr(None, reader)["st_mode"] & 0o777, 0o400)
        ops.fsync(None, 1, writer)
        ops.flush(None, writer)
        ops.release(None, writer)
        self.assertFalse(scratch.closed)
        self.assertEqual(ops.read(None, 20, 0, reader), b"un" + bytes(6) + b"!")
        self.assertEqual(ops.read(None, 20, 0, created), b"next")
        self.assertEqual(ops.getattr("/file")["st_mode"] & 0o777, 0o600)
        ops.release(None, reader)
        self.assertTrue(scratch.closed)
        with self.assertRaises(OSError) as released:
            ops.read(None, 1, 0, reader)
        self.assertEqual(released.exception.errno, errno.EBADF)

    def test_atomic_append_and_truncation_before_and_after_replacement(self):
        ops = self.ops
        original = ops.create("/dest", 0o600)
        ops.write(None, b"discard", 0, original)
        with self.assertRaises(OSError) as denied:
            ops.open("/dest", os.O_RDONLY | os.O_TRUNC)
        self.assertEqual(denied.exception.errno, errno.EBADF)
        self.assertEqual(ops.read(None, 99, 0, original), b"discard")
        a = ops.open("/dest", os.O_WRONLY | os.O_APPEND | os.O_TRUNC)
        b = ops.open("/dest", os.O_WRONLY | os.O_APPEND)
        self.assertEqual(ops.getattr(None, original)["st_size"], 0)
        source = ops.create("/source", 0o600)
        ops.write(None, b"replacement", 0, source)

        def append(handle, value):
            for _ in range(32):
                self.assertEqual(ops.write(None, value, 0, handle), 1)

        with ThreadPoolExecutor(2) as pool:
            for first, second in [(b"a", b"b"), (b"c", b"d")]:
                if first == b"c":
                    ops.rename("/source", "/dest")
                writers = [pool.submit(append, a, first), pool.submit(append, b, second)]
                for task in writers:
                    task.result(timeout=10)
        self.assertCountEqual(ops.read(None, 1024, 0, original), b"abcd" * 32)
        ops.write(None, b"!", 0, a, append=False)
        self.assertEqual(ops.read(None, 1, 0, original), b"!")
        self.assertEqual(ops.read(None, 99, 0, source), b"replacement")
        self.assertEqual(ops.getattr("/dest")["st_ino"], ops.getattr(None, source)["st_ino"])
        scratch = ops.unlinked.scratch
        ops.close()
        self.assertTrue(scratch.closed)

    def test_exhausted_scratch_and_failed_namespace_change_leave_names_intact(self):
        ops = self.ops
        h = ops.create("/large", 0o600)
        ops.write(None, b"ab", PAGE - 1, h)
        ops.unlinked.capacity = 1
        with self.assertRaises(OSError) as full:
            ops.unlink("/large")
        self.assertEqual(full.exception.errno, errno.ENOSPC)
        self.assertEqual(ops.getattr("/large")["st_nlink"], 1)
        self.assertIsNone(ops.unlinked.scratch)
        ops.unlinked.capacity = 4
        with patch.object(ops.fs, "remove", side_effect=InterruptedError(errno.EINTR, "stop")):
            with self.assertRaises(InterruptedError):
                ops.unlink("/large")
        self.assertIsNone(ops.unlinked.scratch)
        self.assertEqual(ops.read(None, 2, PAGE - 1, h), b"ab")
        ops.unlink("/large")
        with patch("linux_handles.os.pwrite", side_effect=[1, 0]):
            with self.assertRaises(OSError) as short:
                ops.write(None, b"cd", PAGE - 1, h)
        self.assertEqual(short.exception.errno, errno.EIO)
        self.assertEqual(ops.read(None, 2, PAGE - 1, h), b"ab")
        ops.write(None, b"cd", PAGE - 1, h)
        self.assertEqual(ops.read(None, 2, PAGE - 1, h), b"cd")
        self.assertLessEqual(os.fstat(ops.unlinked.scratch.fileno()).st_size, 4 * PAGE)

    def test_multiple_recreations_and_synchronous_failure(self):
        ops = self.ops
        first = ops.create("/x", 0o600, os.O_RDWR | os.O_SYNC)
        ops.unlink("/x")
        with patch("linux_handles.os.fsync", side_effect=OSError(errno.EIO, "sync failed")):
            with self.assertRaises(OSError):
                ops.write(None, b"lost", 0, first)
        self.assertEqual(ops.getattr(None, first)["st_size"], 0)
        ops.write(None, b"a", 0, first)
        second = ops.create("/x", 0o600)
        ops.write(None, b"b", 0, second)
        ops.unlink("/x")
        third = ops.create("/x", 0o600)
        ops.write(None, b"c", 0, third)
        self.assertEqual([ops.read(None, 1, 0, fh) for fh in (first, second, third)], [b"a", b"b", b"c"])
        ops.release(None, second)
        self.assertEqual(ops.read(None, 10, 0, first), b"a")
        ops.release(None, first)
        self.assertIsNone(ops.unlinked.scratch)
        self.assertEqual(ops.read(None, 10, 0, third), b"c")

    def test_fchmod_preserves_dirty_mtime(self):
        ops = self.ops
        fd = ops.create("/file", 0o600)
        ops.write(None, b"first", 0, fd)
        for mode in (0o640, 0o400):
            before = ops.getattr(None, fd)["st_mtime"]
            ops.chmod(None, mode, fd)
            after = ops.getattr(None, fd)
            self.assertEqual(after["st_mode"] & 0o777, mode)
            self.assertEqual(after["st_mtime"], before)
            if mode == 0o640:
                ops.unlink("/file")

    def test_hidden_descriptor_setattr_uses_retired_inode_only(self):
        ops = self.ops
        old = ops.create("/file", 0o600)
        hidden = "/.fuse_hidden0000000300000001"
        ops.requests.opcode = ops.requests.UNLINK
        ops.rename("/file", hidden)
        ops.requests.opcode = 0
        new = ops.create("/file", 0o640)
        before = ops.getattr(None, new)
        with self.assertRaises(FileNotFoundError):
            ops.getattr(hidden)
        # FUSE_SETATTR can arrive with libfuse's private path and no fh.
        ops.requests.opcode = ops.requests.SETATTR
        ops.utimens(hidden, (None, 123456789))
        ops.chmod(hidden, 0o400)
        self.assertEqual(ops.getattr(hidden)["st_mtime"], 123456789)
        self.assertEqual(ops.getattr(None, old)["st_mode"] & 0o777, 0o400)
        self.assertEqual(ops.getattr(None, new), before)
        ops.requests.opcode = 0
        with self.assertRaises(FileNotFoundError):
            ops.chmod(hidden, 0o600)
        ops.release(None, old)
        ops.requests.opcode = ops.requests.SETATTR
        with self.assertRaises(OSError) as stale:
            ops.chmod(hidden, 0o600)
        self.assertEqual(stale.exception.errno, errno.ESTALE)
        self.assertEqual(ops.getattr(None, new), before)

    def test_legacy_page_retained_without_sparse_conversion(self):
        ops = self.ops
        h = ops.create("/old", 0o600)
        node = ops.fs.nodes[ops.handles[h].ino]
        legacy = replace(node.edit, size=6, sparse=False)
        with ops.fs.journal.db:
            ops.fs.journal.save(legacy)
            ops.fs.journal.db.execute("INSERT INTO pieces VALUES (?,?,?)", (legacy.key, 0, b"legacy"))
        ops.fs._mark(node, legacy)
        ops.unlink("/old")
        self.assertEqual(ops.read(None, 10, 0, h), b"legacy")
        ops.write(None, b"e!", 4, h)
        self.assertEqual(ops.read(None, 10, 0, h), b"legae!")

    def test_mfusepy_link_argument_order_and_namespace_barrier(self):
        ops = self.ops
        h = ops.create("/note", 0o600)
        ops.write(None, b"x", 0, h)
        root = ops.getattr("/")["st_ino"]
        with patch.object(ops.fs, "symlink", create=True, return_value=100) as create:
            self.assertEqual(ops.symlink("/alias", "sub/é"), 0)
            create.assert_called_once_with(root, "alias", "sub/é")
            self.assertEqual(ops.fs.journal.edits()[0].size, 1)
        with patch.object(ops.fs, "readlink", create=True, return_value="sub/é") as read:
            self.assertEqual(ops.readlink("/note"), "sub/é")
            read.assert_called_once_with(ops.getattr("/note")["st_ino"])


class Published(unittest.TestCase):
    def setUp(self):
        self.mount = gateway.Mount()
        self.addCleanup(self.mount.doCleanups)
        self.mount.setUp()
        self.peer = self.mount.lab

    def test_relative_link_rename_scope_and_read_only_refresh(self):
        self.peer.seed()
        ops = self.mount.connect()
        viewer = self.mount.connect("viewer", viewer=True)
        ops.mkdir("/work/bin", 0o755)
        link = "/work/bin/tool"
        ops.symlink(link, "../note.txt")
        self.assertTrue(stat.S_ISLNK(ops.getattr(link)["st_mode"]))
        self.assertEqual(ops.getattr(link)["st_size"], len(b"../note.txt"))
        self.mount.denied(errno.ELOOP, ops.open, link, os.O_RDWR | os.O_TRUNC)
        self.mount.denied(errno.EINVAL, ops.readlink, "/work/note.txt")
        self.mount.denied(errno.EACCES, ops.rename, link, "/work/tool")
        self.mount.denied(errno.EINVAL, ops.symlink, "/work/absolute", "/etc/hosts")
        self.mount.denied(errno.EACCES, ops.symlink, "/work/out", "../other")
        viewer.fs.refresh()
        self.assertEqual(viewer.readlink(link), "../note.txt")
        self.mount.denied(errno.EROFS, viewer.symlink, "/work/fail", "note.txt")
        ops.rename(link, "/work/bin/moved")
        ops.unlink("/work/bin/moved")
        viewer.fs.refresh()
        self.mount.denied(errno.ENOENT, viewer.getattr, link)
        self.assertEqual(self.peer.paths(), {"work", "work/bin", "work/note.txt"})

    @unittest.skipUnless(os.getenv("DRIFT_TEST_FUSE") == "1", "opt-in Linux FUSE 3 test")
    def test_kernel_symbolic_link_read_write_and_containment(self):
        self.peer.seed()
        with self.mount.kernel() as point:
            self.mount.client(point, """
import stat
check = unittest.TestCase()
folder = path.parent / "bin"
folder.mkdir()
alias = folder / "tool"
alias.symlink_to("../note.txt")
check.assertTrue(stat.S_ISLNK(alias.lstat().st_mode))
check.assertEqual(os.readlink(alias), "../note.txt")
check.assertEqual(alias.read_bytes(), b"base")
with alias.open("r+b", buffering=0) as handle:
    handle.write(b"edit")
    os.fsync(handle.fileno())
check.assertEqual((path.parent / "note.txt").read_bytes(), b"edit")
with check.assertRaises(OSError):
    (folder / "absolute").symlink_to("/etc/hosts")
with check.assertRaises(OSError):
    (folder / "escape").symlink_to("../../outside")
with check.assertRaises(OSError):
    alias.rename(path)
alias.unlink()
folder.rmdir()
""")
        self.peer.invoke(self.peer.b)
        self.assertEqual((self.peer.b / "note.txt").read_bytes(), b"edit")
        self.assertEqual(self.peer.paths(), {"work", "work/note.txt"})

    def test_large_replaced_file_keeps_pinned_bytes_and_private_extents(self):
        size = (9 << 20) + 4
        self.peer.seed(b"." * (size - 4) + b"tail")
        ops = self.mount.connect()
        self.addCleanup(ops.close)
        old = ops.open("/work/note.txt", os.O_RDWR)
        ops.write(None, b"mine", 0, old)
        tmp = ops.create("/work/tmp", 0o600)
        ops.write(None, b"peer-visible", 0, tmp)
        before = self.peer.meter()["file_bytes"]
        ops.rename("/work/tmp", "/work/note.txt")
        self.assertEqual(self.peer.meter()["file_bytes"], before)
        self.assertEqual(os.fstat(ops.unlinked.scratch.fileno()).st_size, 4)
        self.assertTrue(ops.fs.synchronize(force=True))
        ops.fs.pages.cache.clear()
        self.assertEqual(ops.read(None, 4, 0, old), b"mine")
        self.assertEqual(ops.read(None, 4, size - 4, old), b"tail")
        ops.write(None, b"hidden", 2 * PAGE, old)
        ops.fsync(None, 0, old)
        self.assertFalse(ops.fs.synchronize(force=True))
        self.assertEqual(self.peer.paths(), {"work", "work/note.txt"})
        self.peer.invoke(self.peer.b)
        self.assertEqual((self.peer.b / "note.txt").read_bytes(), b"peer-visible")

    def test_clean_unlink_needs_no_scratch_or_eager_download(self):
        self.peer.seed(b"original")
        ops = self.mount.connect()
        self.addCleanup(ops.close)
        h = ops.open("/work/note.txt", os.O_RDWR)
        ops.unlink("/work/note.txt")
        self.assertIsNone(ops.unlinked.scratch)
        self.assertEqual(ops.fs.status()["received"], 0)
        self.assertEqual(ops.read(None, 16, 0, h), b"original")
        ops.truncate(None, 2, h)
        ops.truncate(None, 8, h)
        self.assertEqual(ops.read(None, 16, 0, h), b"or" + bytes(6))
        self.assertEqual(self.peer.paths(), {"work"})

    def test_offline_retained_ranges_preserve_pinned_gaps_and_unflushed_tail(self):
        self.peer.seed(b"abcdefghijklmnop")
        ops = self.mount.connect()
        self.addCleanup(ops.close)
        h = ops.open("/work/note.txt", os.O_RDWR)
        ops.write(None, b"XY", 1, h)
        ops.fsync(None, 0, h)
        ops.write(None, b"123", 7, h)
        ops.write(None, b"!", 8, h)
        with patch.object(ops.fs.api, "read", side_effect=local.live.astra.Interrupted("offline")) as read:
            ops.unlink("/work/note.txt")
            self.assertEqual(ops.read(None, 3, 7, h), b"1!3")
            ops.write(None, b"+", 2, h)
            ops.write(None, b"Z", 12, h)
            ops.fsync(None, 0, h)
            self.assertEqual(ops.read(None, 2, 1, h), b"X+")
            self.assertFalse(read.called)
            self.mount.denied(errno.ENETDOWN, ops.read, None, 3, 1, h)
        self.assertEqual(ops.read(None, 99, 0, h), b"aX+defg1!3klZnop")
        ops.truncate(None, 9, h)
        ops.truncate(None, 16, h)
        self.assertEqual(ops.read(None, 99, 0, h), b"aX+defg1!" + bytes(7))
        self.assertEqual(ops.fs.status()["pending"], 0)

    @unittest.skipUnless(os.getenv("DRIFT_TEST_FUSE") == "1", "opt-in Linux FUSE 3 test")
    def test_kernel_replace_open_remote_name_without_publishing_hidden_steps(self):
        self.peer.seed(b"retired")
        before = self.peer.api.head("shots")
        with self.mount.kernel() as point:
            self.mount.client(point, """
check = unittest.TestCase()
note = path.with_name("note.txt")
with note.open("r+b", buffering=0) as old:
    path.write_bytes(b"new")
    path.replace(note)
    check.assertEqual(os.fstat(old.fileno()).st_nlink, 0)
    check.assertEqual(old.read(), b"retired")
    os.pwrite(old.fileno(), b"private", 0)
    os.fsync(old.fileno())
    check.assertEqual(note.read_bytes(), b"new")
""")
        tip = self.peer.api.head("shots")
        # A mode change can be a separate commit. Inspect every intervening
        # tree for both a deletion window and any published temporary names.
        log = self.peer.api.json(f"log?ref={tip}&limit=8")["commits"]
        boundary = [commit["id"] for commit in log].index(before)
        self.assertGreater(boundary, 0)
        for commit in log[:boundary]:
            paths = {e["path"] for e in self.peer.api.tree(commit["id"])["entries"]}
            self.assertIn("work/note.txt", paths)
            self.assertFalse(any(".fuse_hidden" in p for p in paths))
        self.assertEqual(self.peer.paths(), {"work", "work/note.txt"})
        self.peer.invoke(self.peer.b)
        self.assertEqual((self.peer.b / "note.txt").read_bytes(), b"new")

    @unittest.skipUnless(os.getenv("DRIFT_TEST_FUSE") == "1", "opt-in Linux FUSE 3 test")
    def test_kernel_unlink_and_replace(self):
        self.peer.seed()
        with self.mount.kernel() as point:
            self.mount.client(point, """
check = unittest.TestCase()
with path.open("w+b", buffering=0) as old:
    old.write(b"first")
    modified = os.fstat(old.fileno()).st_mtime_ns
    os.fchmod(old.fileno(), 0o640)
    check.assertEqual(os.fstat(old.fileno()).st_mtime_ns, modified)
    path.unlink()
    check.assertEqual(os.fstat(old.fileno()).st_nlink, 0)
    with path.open("w+b", buffering=0) as target:
        target.write(b"second")
        other = path.with_name("incoming")
        other.write_bytes(b"third")
        other.replace(path)
        check.assertEqual(os.fstat(target.fileno()).st_nlink, 0)
        visible = path.stat()
        stamp = 1700034567891234567
        for retained in (old, target):
            fd = retained.fileno()
            os.utime(fd, ns=(stamp, stamp))
            os.fchmod(fd, 0o400)
            check.assertEqual(os.fstat(fd).st_mtime_ns, stamp)
            check.assertEqual(os.fstat(fd).st_mode & 0o777, 0o400)
        check.assertEqual(path.stat().st_mtime_ns, visible.st_mtime_ns)
        check.assertEqual(path.stat().st_mode, visible.st_mode)
        check.assertEqual(os.pwrite(old.fileno(), b"!", 5), 1)
        check.assertEqual(os.fstat(old.fileno()).st_size, 6)
        os.ftruncate(target.fileno(), 3)
        os.fsync(target.fileno())
        check.assertEqual(os.pread(old.fileno(), 20, 0), b"first!")
        check.assertEqual(os.pread(target.fileno(), 20, 0), b"sec")
        check.assertEqual(path.read_bytes(), b"third")
        check.assertFalse(list(path.parent.glob(".fuse_hidden*")))
# An application-supplied name that looks like a libfuse temporary is real.
literal = path.parent / ".fuse_hidden0000000300000001"
with path.open("r+b", buffering=0) as kept:
    path.rename(literal)
    check.assertEqual(literal.read_bytes(), b"third")
    check.assertEqual(os.fstat(kept.fileno()).st_nlink, 1)
    literal.rename(path)
""")
        self.peer.invoke(self.peer.b)
        self.assertEqual((self.peer.b / "sample").read_bytes(), b"third")
        self.assertEqual(self.peer.paths(), {"work", "work/note.txt", "work/sample"})


if __name__ == "__main__":
    unittest.main(verbosity=2)
