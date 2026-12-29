"""Exercise the Linux live volume over a real gateway, optionally through /dev/fuse."""

from __future__ import annotations

import contextlib
import errno
import io
import json
import os
import select
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "tests")]
import astra_mount as live
import test_astra_sync as peer


def eventually(check):
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        try:
            if check():
                return
        except FileNotFoundError:
            pass
        time.sleep(0.15)
    raise AssertionError("live branch did not converge")


class Mount(unittest.TestCase):
    def setUp(self, *, batch_small=False):
        # Share the isolated gateway fixture and use the ordinary-files client
        # as the independent peer. Its worker can only edit shots/work.
        self.lab = peer.SyncTest()
        self.addCleanup(self.lab.doCleanups)
        self.lab.setUp(batch_small=batch_small)
        self.root = self.lab.root.resolve()
        self.env = self.lab.env

    def connect(self, name="journal", *, viewer=False):
        token = self.root / "tokens" / ("viewer.token" if viewer else "worker.token")
        api = live.astra.Gateway(self.env["ASTRA_URL"], token)
        self.addCleanup(api.close)
        fs = live.FileSystem(api, "shots", self.root / name, delay=0)
        self.addCleanup(fs.close)
        return live.Operations(fs)

    def denied(self, code, operation, *args):
        with self.assertRaises(OSError) as exc:
            operation(*args)
        self.assertEqual(exc.exception.errno, code)

    def test_scope_and_local_durability_across_disconnect(self):
        ops = self.connect()
        self.denied(errno.EACCES, ops.mkdir, "/outside", 0o755)
        self.denied(errno.EINVAL, ops.mkdir, "/../outside", 0o755)
        self.denied(errno.EILSEQ, ops.mkdir, "/\udcff", 0o755)
        ops.mkdir("/work", 0o755)
        self.denied(errno.EACCES, ops.create, "/work/.DS_Store", 0o600)
        handle = ops.create("/work/edit", 0o600)
        self.assertEqual(ops.write(None, b"durable", 5, handle), 7)
        ops.fsync(None, 0, handle)
        with patch.object(ops.fs.remote, "head", side_effect=live.astra.Interrupted("offline")):
            sync = live.Sync(ops.fs)
            sync.thread.start()
            self.assertFalse(sync.finish())
        resumed = self.connect()
        h = resumed.open("/work/edit", os.O_RDONLY)
        self.assertEqual(resumed.read(None, 100, 0, h), bytes(5) + b"durable")
        self.denied(errno.EBADF, resumed.write, None, b"x", 0, h)
        self.assertTrue(resumed.fs.synchronize(force=True))
        readonly = self.connect("viewer", viewer=True)
        self.assertFalse(readonly.getattr("/work/edit")["st_mode"] & 0o222)
        self.denied(errno.EROFS, readonly.open, "/work/edit", os.O_WRONLY)
        self.denied(errno.EROFS, readonly.unlink, "/work/edit")
        self.lab.invoke(self.lab.a)
        self.assertEqual((self.lab.a / "edit").read_bytes(), bytes(5) + b"durable")

    def test_lost_rename_http_reply_keeps_a_pending_write_on_the_new_name(self):
        self.lab.seed()
        ops = self.connect()
        handle = ops.open("/work/note.txt", os.O_RDWR)
        ops.write(None, b"edit", 0, handle)
        send = ops.fs.api.json

        def lost_reply(route, *args, **kwargs):
            result = send(route, *args, **kwargs)
            if route == "apply":
                raise live.astra.Interrupted("lost reply after the gateway committed")
            return result

        with patch.object(ops.fs.api, "json", side_effect=lost_reply):
            self.denied(errno.ENETDOWN, ops.rename, "/work/note.txt", "/work/accepted.txt")
        ops.fs.close()
        resumed = self.connect()
        self.denied(errno.ENOENT, resumed.getattr, "/work/note.txt")
        self.assertEqual(resumed.fs.status()["conflicts"], 0)
        self.assertTrue(resumed.fs.synchronize(force=True))
        self.lab.invoke(self.lab.b)
        self.assertEqual([p.name for p in self.lab.b.iterdir()], ["accepted.txt"])
        self.assertEqual((self.lab.b / "accepted.txt").read_bytes(), b"edit")
        self.assertEqual(resumed.fs.status()["pending"], 0)

    def test_open_handles_append_rename_modes_and_removal(self):
        ops = self.connect()
        ops.mkdir("/work", 0o755)
        d = ops.opendir("/work")
        h = ops.create("/work/a", 0o600, os.O_RDWR | os.O_APPEND)
        ops.write(None, b"one", 0, h)
        ops.write(None, b"two", 0, h)
        ops.write(None, b"ONE", 0, h, append=False)
        self.assertEqual(ops.read(None, 9, 0, h), b"ONEtwo")
        target = ops.create("/work/b", 0o644)
        self.denied(errno.EEXIST, ops.rename, "/work/a", "/work/b", 1)
        self.denied(errno.EOPNOTSUPP, ops.rename, "/work/a", "/work/b", 2)
        ops.rename("/work/a", "/work/b")
        self.assertEqual(ops.write(None, b"old", 0, target), 3)
        self.assertEqual(ops.read(None, 9, 0, target), b"old")
        self.assertEqual(ops.read(None, 9, 0, h), b"ONEtwo")
        ops.release(None, target)
        ops.truncate(None, 4, h)
        ops.chmod(None, 0o640, h)
        ops.utimens(None, (None, 123), h)
        self.assertEqual(ops.getattr(None, h)["st_mtime"], 123)
        ops.fsyncdir(None, 0, d)
        self.assertEqual(ops.readdir(None, d), [".", "..", "b"])
        self.assertTrue(ops.fs.synchronize(force=True))
        self.assertEqual(ops.getattr("/work/b")["st_mode"] & 0o777, 0o640)
        self.assertGreater(ops.statfs("/")["f_blocks"], 0)
        self.assertEqual(ops.read(None, 10, 0, h), b"ONEt")
        ops.release(None, h)
        self.denied(errno.EBADF, ops.read, None, 1, 0, h)
        self.denied(errno.ENOTEMPTY, ops.rmdir, "/work")
        ops.releasedir(None, d)
        ops.unlink("/work/b")
        ops.rmdir("/work")
        self.assertEqual(self.lab.paths(), set())

    def test_bounded_late_seek_and_remote_refresh(self):
        self.lab.invoke(self.lab.a)
        size = (9 << 20) + 3
        movie = self.lab.a / "movie.mp4"
        movie.write_bytes(b"a" * size)
        self.lab.invoke(self.lab.a)
        ops = self.connect()
        handle = ops.open("/work/movie.mp4", os.O_RDWR)
        offset = (8 << 20) - 5
        for _ in range(2):
            self.assertEqual(ops.read(None, 17, offset, handle), b"a" * 17)
        self.assertEqual(ops.fs.status()["received"], 2 * live.PAGE)
        self.assertEqual(self.lab.meter()["file_bytes"], 2 * live.PAGE)
        movie.write_bytes(b"peer")
        self.lab.invoke(self.lab.a)
        ops.fs.synchronize()
        self.denied(errno.ESTALE, ops.write, None, b"stale", 0, handle)
        ops.release(None, handle)
        handle = ops.open("/work/movie.mp4", os.O_RDONLY)
        self.assertEqual(ops.read(None, 100, 0, handle), b"peer")

    def test_divergent_edits_keep_both_versions(self):
        self.lab.seed()
        ops = self.connect()
        handle = ops.open("/work/note.txt", os.O_RDWR)
        ops.write(None, b"mine", 0, handle)
        (self.lab.a / "note.txt").write_bytes(b"peer")
        self.lab.invoke(self.lab.a)
        ops.fs.synchronize(force=True)
        self.assertEqual(ops.fs.status()["conflicts"], 1)
        self.assertEqual(ops.read(None, 4, 0, handle), b"mine")
        self.lab.invoke(self.lab.b)
        self.assertEqual((self.lab.b / "note.txt").read_bytes(), b"peer")
        self.assertEqual([p.read_bytes() for p in self.lab.b.glob("*conflict*")], [b"mine"])

    def test_write_while_fetching_a_replacement_keeps_the_old_base(self):
        self.lab.seed()
        ops = self.connect()
        handle = ops.open("/work/note.txt", os.O_RDWR)
        (self.lab.a / "note.txt").write_bytes(b"peer")
        self.lab.invoke(self.lab.a)
        fetch = ops.fs.remote.tree

        def during_fetch(pin):
            tree = fetch(pin)
            # The worker has fetched the new tree but has yet to install it.
            ops.write(None, b"ca", 0, handle)
            ops.write(None, b"f", 2, handle)
            return tree

        with patch.object(ops.fs.remote, "tree", side_effect=during_fetch):
            ops.fs.refresh()
        self.assertEqual(ops.read(None, 10, 0, handle), b"cafe")
        fresh = ops.open("/work/note.txt", os.O_RDONLY)
        self.assertEqual(ops.read(None, 10, 0, fresh), b"peer")
        self.assertTrue(ops.fs.synchronize(force=True))
        self.lab.invoke(self.lab.b)
        self.assertEqual((self.lab.b / "note.txt").read_bytes(), b"peer")
        self.assertEqual([p.read_bytes() for p in self.lab.b.glob("*conflict*")], [b"cafe"])

    def test_ack_of_frozen_write_keeps_newer_writes_across_restart(self):
        self.lab.seed()
        ops = self.connect()
        handle = ops.open("/work/note.txt", os.O_RDWR)
        ops.write(None, b"mine", 0, handle)
        send = ops.fs.remote.json

        def before_ack(route, *args, **kwargs):
            reply = send(route, *args, **kwargs)
            if route == "patch":
                ops.write(None, b"d_", 0, handle)
                ops.write(None, b"on", 1, handle)
            return reply

        with patch.object(ops.fs.remote, "json", side_effect=before_ack):
            self.assertTrue(ops.fs.synchronize(force=True))
        self.lab.invoke(self.lab.a)
        self.assertEqual((self.lab.a / "note.txt").read_bytes(), b"mine")
        self.assertEqual(ops.read(None, 10, 0, handle), b"done")
        ops.fsync(None, 0, handle)
        ops.fs.close()
        resumed = self.connect()
        self.assertEqual(resumed.fs.status()["pending"], 1)
        self.assertEqual(resumed.fs.status()["conflicts"], 0)
        self.assertTrue(resumed.fs.synchronize(force=True))
        self.lab.invoke(self.lab.b)
        self.assertEqual((self.lab.b / "note.txt").read_bytes(), b"done")
        self.assertEqual(self.lab.paths(), {"work", "work/note.txt"})

    def test_peer_wins_publication_race_while_writer_appends(self):
        self.lab.seed()
        ops = self.connect()
        handle = ops.open("/work/note.txt", os.O_RDWR)
        ops.write(None, b"mine", 0, handle)
        send = ops.fs.remote.json

        def before_send(route, *args, **kwargs):
            if route == "patch":
                # The outgoing patch still names the old head.
                (self.lab.a / "note.txt").write_bytes(b"peer")
                self.lab.invoke(self.lab.a)
                ops.write(None, b"!", 4, handle)
            return send(route, *args, **kwargs)

        with (
            patch.object(ops.fs.remote, "json", side_effect=before_send),
            self.assertRaises(live.astra.Conflict),
        ):
            ops.fs.synchronize(force=True)
        self.assertEqual(ops.read(None, 10, 0, handle), b"mine!")
        self.assertTrue(ops.fs.synchronize(force=True))
        self.lab.invoke(self.lab.b)
        self.assertEqual((self.lab.b / "note.txt").read_bytes(), b"peer")
        self.assertEqual([p.read_bytes() for p in self.lab.b.glob("*conflict*")], [b"mine!"])

    def test_an_open_writer_cannot_overwrite_a_new_revision_after_own_save(self):
        self.lab.seed()
        ops = self.connect()
        handle = ops.open("/work/note.txt", os.O_RDWR)
        ops.write(None, b"mine", 0, handle)
        self.assertTrue(ops.fs.synchronize(force=True))
        self.lab.invoke(self.lab.a)
        (self.lab.a / "note.txt").write_bytes(b"peer")
        self.lab.invoke(self.lab.a)
        ops.fs.synchronize()
        self.denied(errno.ESTALE, ops.write, None, b"late", 0, handle)
        self.assertEqual(ops.fs.status()["pending"], 0)

    def test_lost_ack_and_later_peer_save_retire_the_old_handle(self):
        self.lab.seed()
        ops = self.connect()
        handle = ops.open("/work/note.txt", os.O_RDWR)
        ops.write(None, b"mine", 0, handle)
        send = ops.fs.remote.json

        def disconnect(route, *args, **kwargs):
            response = send(route, *args, **kwargs)
            if route == "patch":
                raise live.astra.Interrupted("lost patch acknowledgment")
            return response

        with patch.object(ops.fs.remote, "json", disconnect), self.assertRaises(live.astra.Interrupted):
            ops.fs.synchronize(force=True)
        self.lab.invoke(self.lab.a)
        (self.lab.a / "note.txt").write_bytes(b"peer")
        self.lab.invoke(self.lab.a)
        ops.fs.refresh()
        self.denied(errno.ESTALE, ops.write, None, b"late", 0, handle)
        self.assertEqual(ops.fs.status()["pending"], 0)
        fresh = ops.open("/work/note.txt", os.O_RDONLY)
        self.assertEqual(ops.read(None, 4, 0, fresh), b"peer")

    def test_mountpoint_is_private_empty_locked_and_revalidated(self):
        point = self.root / "mount"
        with patch.object(live, "mounted", return_value=False):
            with live.mountpoint(point) as validate:
                with self.assertRaises(BlockingIOError), live.mountpoint(point):
                    self.fail("duplicate lock")
                (point / ".hidden").touch()
                self.denied(errno.EBUSY, validate)
            with self.assertRaises(OSError), live.mountpoint(point):
                self.fail("nonempty mount accepted")
            (point / ".hidden").unlink()
            point.chmod(0o755)
            with self.assertRaises(live.astra.Error), live.mountpoint(point):
                self.fail("public mount accepted")
            point.chmod(0o700)
            with live.mountpoint(point) as validate:
                point.rename(self.root / "moved")
                point.mkdir(0o700)
                self.denied(errno.ESTALE, validate)
            alias = self.root / "alias"
            alias.symlink_to(point)
            with self.assertRaises(OSError), live.mountpoint(alias):
                self.fail("symlink mount accepted")
        with patch.object(os, "getuid", return_value=0), self.assertRaises(live.astra.Error):
            live.run(None)

    @contextlib.contextmanager
    def kernel(self, *, readonly=False, pin=None):
        # Keep the mount outside the gateway fixture. Never recursively clean
        # any mountpoint until a successful unmount is independently observed.
        scratch = Path(tempfile.mkdtemp(prefix="astra-live-mount-"))
        point = scratch / "private drive"
        command = [
            sys.executable, "-IB", ROOT / "scripts/astra_mount.py", point,
            "--state-dir", scratch / "journal",
        ]
        environment = self.env.copy()
        if pin is not None:
            command += ["--pin", pin]
        if readonly:
            command.append("--read-only")
            environment["ASTRA_TOKEN_FILE"] = str(self.root / "tokens/viewer.token")
        proc = subprocess.Popen(
            command, env=environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            cwd=scratch, stdin=subprocess.DEVNULL,
        )
        try:
            self.assertTrue(select.select([proc.stdout], [], [], 30)[0], "mount startup timed out")
            line = proc.stdout.readline()
            if not line:
                self.fail(f"mount failed: {proc.stderr.read()!r}")
            status = json.loads(line)
            self.assertEqual(status["writable"], not readonly)
            if pin is not None:
                self.assertEqual(status["commit"], pin)
                self.assertIsNone(status["branch"])
            self.assertTrue(live.mounted(point))
            yield point
        finally:
            try:
                if live.mounted(point):
                    subprocess.run(["fusermount3", "-u", point], check=True, timeout=15)
                stdout, stderr = proc.communicate(timeout=30)
                self.assertEqual(proc.returncode, 0, (stdout, stderr))
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=20)
                if not live.mounted(point):
                    shutil.rmtree(scratch)

    def client(self, point, source):
        # Keep the gateway process out of kernel waits on the volume it serves.
        # On emulated Linux a new native subprocess can otherwise block behind
        # an outstanding FUSE syscall made by a sibling thread of the gateway.
        setup = (
            "import os, sys, time, unittest\nfrom pathlib import Path\n"
            "point = Path(sys.argv[1])\npath = point / 'work' / 'sample'\n"
        )
        subprocess.run(
            [sys.executable, "-IB", "-c", setup + source, point], check=True, timeout=35
        )

    def test_pin_requires_read_only_and_excludes_explicit_branch(self):
        for flags in ([], ["-b", "shots", "--read-only"]):
            with patch.object(live, "run") as run, patch("sys.stderr"), self.assertRaises(SystemExit):
                live.main(["unused", "--pin", "a" * 64, *flags])
            run.assert_not_called()

    @unittest.skipUnless(os.getenv("DRIFT_TEST_FUSE") == "1", "opt-in Linux FUSE 3 test")
    def test_real_pin_rejects_a_branch_name(self):
        with contextlib.redirect_stderr(io.StringIO()) as error:
            self.assertEqual(live.main(["unused", "--read-only", "--pin", "shots"]), 1)
        self.assertIn("expected a lowercase commit ID", error.getvalue())

    @unittest.skipUnless(os.getenv("DRIFT_TEST_FUSE") == "1", "opt-in Linux FUSE 3 test")
    def test_real_pin_is_immutable_while_readonly_branch_follows_peer(self):
        self.lab.seed(b"old")
        old = self.lab.api.head("shots")
        with self.kernel(readonly=True, pin=old) as snapshot, self.kernel(readonly=True) as branch:
            for point in (snapshot, branch):
                self.client(point, """
check = unittest.TestCase()
check.assertEqual(path.with_name("note.txt").stat().st_size, 3)
check.assertFalse(path.exists())
""")
            (self.lab.a / "note.txt").write_bytes(b"changed")
            (self.lab.a / "sample").write_bytes(b"new")
            self.lab.invoke(self.lab.a)
            self.client(branch, """
deadline = time.monotonic() + 15
while not path.exists() and time.monotonic() < deadline:
    time.sleep(.05)
check = unittest.TestCase()
check.assertEqual(path.read_bytes(), b"new")
check.assertEqual(path.with_name("note.txt").read_bytes(), b"changed")
""")
            # Neither client read the old body before the branch advanced.
            self.client(snapshot, """
import errno
check = unittest.TestCase()
note = path.with_name("note.txt")
check.assertFalse(path.exists())
check.assertEqual(note.read_bytes(), b"old")
check.assertEqual(note.stat().st_size, 3)
with check.assertRaises(OSError) as denied:
    note.write_bytes(b"overwrite")
check.assertIn(denied.exception.errno, (errno.EROFS, errno.EACCES))
""")
        self.assertNotEqual(self.lab.api.head("shots"), old)
        with self.kernel(readonly=True, pin=old) as cold:
            self.client(cold, """
unittest.TestCase().assertEqual(path.with_name("note.txt").read_bytes(), b"old")
unittest.TestCase().assertFalse(path.exists())
""")

    @unittest.skipUnless(os.getenv("DRIFT_TEST_FUSE") == "1", "opt-in Linux FUSE 3 test")
    def test_real_linux_volume(self):
        with self.kernel() as point:
            self.client(point, """
(point / "work").mkdir()
with unittest.TestCase().assertRaises(PermissionError):
    (point / "other").mkdir()
check = unittest.TestCase()
with (
    path.open("wb", buffering=0) as out,
    path.open("ab", buffering=0) as tail,
    path.open("rb") as reader,
):
    check.assertEqual(out.write(b"fi"), 2)
    check.assertEqual(tail.write(b"rst"), 3)
    check.assertEqual(os.fstat(reader.fileno()).st_size, 5)
    check.assertEqual(os.pread(reader.fileno(), 10, 0), b"first")
    os.fsync(out.fileno())
""")
            eventually(lambda: "work/sample" in self.lab.paths())
            self.lab.invoke(self.lab.a)
            peer_file = self.lab.a / "sample"
            self.assertEqual(peer_file.read_bytes(), b"first")
            peer_file.write_bytes(b"other")
            self.lab.invoke(self.lab.a)
            self.client(point, """
for attempt in range(150):
    if path.read_bytes() == b"other":
        break
    time.sleep(0.15)
else:
    raise AssertionError("live branch did not refresh")
with path.open("ab", buffering=0) as out:
    out.write(b"!")
# Exercise flush on close without a preceding fsync.
unittest.TestCase().assertEqual(path.read_bytes(), b"other!")
""")
        # The unmount drain must publish the most recent local write.
        self.lab.invoke(self.lab.a)
        self.assertEqual(peer_file.read_bytes(), b"other!")

    @unittest.skipUnless(os.getenv("DRIFT_TEST_FUSE") == "1", "opt-in Linux FUSE 3 test")
    def test_real_read_only_late_seek(self):
        self.lab.invoke(self.lab.a)
        source = self.lab.a / "sample"
        source.write_bytes(b"a" * (8 << 20) + b"b" * (1 << 20))
        self.lab.invoke(self.lab.a)
        before = self.lab.meter()
        with self.kernel(readonly=True) as point:
            self.client(point, """
with path.open("rb", buffering=0) as inp:
    for _ in range(2):
        data = os.pread(inp.fileno(), 17, (8 << 20) - 5)
        unittest.TestCase().assertEqual(data, b"a" * 5 + b"b" * 12)
with unittest.TestCase().assertRaises(OSError):
    path.write_bytes(b"denied")
""")
        after = self.lab.meter()
        self.assertEqual(after["file_bytes"] - before["file_bytes"], 2 * live.PAGE)
        self.assertEqual(after["ranges"] - before["ranges"], 1)
        self.assertEqual(after["whole_files"], before["whole_files"])
        self.assertEqual(after["upload_bytes"], before["upload_bytes"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
