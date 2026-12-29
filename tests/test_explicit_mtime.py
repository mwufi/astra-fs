"""Exercise timestamp publication against the reference store or DRIFT_BIN."""

import contextlib
import errno
import io
import os
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from drive_contention import FileSystem, astra, astra_auth, service
from bridges.cloud.origin import Origin

STAMP = 1_700_000_000_123_456_789


def timestamp(path, ns):
    return {"op": "timestamp", "path": path, "mtime": ns}


class ExplicitTime(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.home = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.store = self.home / "objects"
        binary = os.environ.get("DRIFT_BIN")
        self.url = stack.enter_context(service(self.home, [], binary))
        self.fs = self.connect("writer")

    def connect(self, folder, role="agent", ref="main"):
        api = astra.Gateway(self.url, self.home / f"keys/{role}.token")
        self.addCleanup(api.close)
        drive = FileSystem(api, ref, self.home / folder, delay=0)
        self.addCleanup(drive.close)
        return drive

    def reopen(self, pending):
        self.fs.close()
        self.fs = self.connect("writer")
        self.assertEqual(self.fs.status()["pending"], pending)
        self.assertEqual(self.fs.status()["conflicts"], 0)
        return self.fs

    def create(self, publish=True):
        ino = self.fs.create(1, "asset", 0o644)
        self.fs.write(ino, 0, b"content")
        if publish:
            self.assertTrue(self.fs.synchronize())
        return ino

    def test_clean_file_and_nonempty_directory_keep_exact_times_and_identity(self):
        fs = self.fs
        parent = fs.create(1, "project", 0o750, directory=True)
        ino = fs.create(parent, "file", 0o644)
        fs.write(ino, 0, b"immutable bytes")
        self.assertTrue(fs.synchronize())
        original = fs.pin
        peer = self.connect("peer")
        peer_dir = peer.lookup(1, "project")
        peer_file = peer.lookup(peer_dir, "file")
        before = fs.api.json("meter")
        packs = {p: p.stat().st_mtime_ns for p in (self.store / "packs").glob("*/*")}
        self.assertTrue(packs)
        fs.setattr(parent, mtime=-42)
        fs.setattr(ino, mtime=STAMP, mode=0o640)
        fs.fsync(ino)
        self.assertEqual(fs.lookup(parent, "file"), ino)
        self.assertEqual(fs.status()["pending"], 0)
        self.assertEqual(fs.api.json("meter"), before)
        self.assertEqual(packs, {p: p.stat().st_mtime_ns for p in (self.store / "packs").glob("*/*")})
        peer.refresh()
        self.assertEqual(peer.lookup(peer_dir, "file"), peer_file)
        self.assertEqual(fs.getattr(parent)["mtime"], -42)
        self.assertEqual(fs.getattr(ino)["mtime"], STAMP)
        for reader in (peer, self.reopen(0)):
            directory = reader.lookup(1, "project")
            file = reader.lookup(directory, "file")
            self.assertEqual(reader.getattr(directory)["mtime"], -42)
            self.assertEqual(reader.getattr(directory)["mode"], 0o750)
            self.assertEqual(reader.getattr(file)["mtime"], STAMP)
            self.assertEqual(reader.getattr(file)["mode"], 0o640)
            self.assertEqual(reader.read(file, 0, 64), b"immutable bytes")
        # The independent v1 reader must agree with both the live and pinned tree.
        with contextlib.closing(Origin(self.store)) as reference:
            self.assertEqual(reference.tree(peer.pin), peer.api.tree("main"))
            self.assertEqual(reference.tree(original), peer.api.tree(original))
            with reference.view(original) as old, reference.view(peer.pin) as new:
                self.assertEqual(new.entries["project/file"],
                                 dict(old.entries["project/file"], mode=0o640, mtime=STAMP))
                self.assertEqual(new.entries["project"], dict(old.entries["project"], mtime=-42))
        peer.write(peer_file, 0, b"X")
        self.assertTrue(peer.synchronize())
        self.fs.refresh()
        self.assertEqual(self.fs.getattr(self.fs.lookup(1, "project"))["mtime"], -42)

    def test_dirty_stamp_survives_chmod_and_reopen_but_not_later_data_changes(self):
        fs = self.fs
        ino = self.create(publish=False)
        fs.setattr(ino, mtime=0)
        fs.setattr(ino, mode=0o600)
        fs.fsync(ino)
        fs = self.reopen(1)
        ino = fs.lookup(1, "asset")
        self.assertEqual(fs.getattr(ino)["mtime"], 0)
        self.assertTrue(fs.synchronize())
        self.assertEqual(fs.getattr(ino)["mtime"], 0)
        self.assertEqual(fs.getattr(ino)["mode"], 0o600)
        fs.setattr(ino, size=4, mtime=STAMP)
        self.assertTrue(fs.synchronize())
        self.assertEqual(fs.getattr(ino)["mtime"], STAMP)
        fs.write(ino, 0, b"B")
        fs.setattr(ino, mtime=0)
        fs.write(ino, 1, b"C")
        self.assertTrue(fs.synchronize())
        self.assertNotEqual(fs.getattr(ino)["mtime"], 0)
        fs.write(ino, 0, b"A")
        fs.setattr(ino, mtime=STAMP)
        fs.setattr(ino, size=2)
        self.assertTrue(fs.synchronize())
        self.assertNotEqual(fs.getattr(ino)["mtime"], STAMP)
        self.assertEqual(fs.read(ino, 0, 8), b"AC")

    def interrupt_patch(self, *, legacy=False, during=None):
        fs = self.fs
        send = fs.remote.json

        def interrupt(route, *args, **kwargs):
            if route != "patch":
                return send(route, *args, **kwargs)
            if legacy:
                # Recreate an old journal between the content CAS and the
                # separate timestamp call. Upgrades still owe that timestamp.
                attempt, = fs.journal.attempts()
                request = dict(args[0])
                request.pop("mode")
                request.pop("mtime")
                pin = send("patch", request)["commit"]
                fs._record(replace(attempt, atomic_metadata=False, commit=pin))
            else:
                send(route, *args, **kwargs)
            if during:
                during()
            raise astra.Interrupted("interrupted patch")

        with patch.object(fs.remote, "json", interrupt), self.assertRaises(astra.Interrupted):
            fs.synchronize()
        self.assertEqual(fs.status()["pending"], 1)

    def interrupt_upload(self):
        # A new file now publishes mode and timestamp in the same transaction
        # as its bytes. Lose that acknowledgement before writing the receipt.
        transfer = astra.transfer

        def interrupt(*args):
            transfer(*args)
            raise astra.Interrupted("interrupted atomic upload")

        with patch.object(astra, "transfer", interrupt), self.assertRaises(astra.Interrupted):
            self.fs.synchronize()
        self.assertEqual(self.fs.status()["pending"], 1)

    def test_receipt_retries_only_timestamp_and_preserves_a_peer_chmod(self):
        fs = self.fs
        ino = self.create()
        fs.write(ino, 0, b"X")
        fs.setattr(ino, mtime=STAMP)
        self.interrupt_patch(legacy=True)
        peer = self.connect("peer")
        peer.setattr(peer.lookup(1, "asset"), mode=0o600)
        before = peer.api.json("meter")
        fs = self.reopen(1)
        self.assertTrue(fs.synchronize())
        self.assertEqual(fs.api.json("meter")["upload_bytes"], before["upload_bytes"])
        self.assertEqual(fs.api.json("meter")["patch_bytes"], 1)
        peer.refresh()
        attrs = peer.getattr(peer.lookup(1, "asset"))
        self.assertEqual((attrs["mode"], attrs["mtime"]), (0o600, STAMP))

    def test_lost_metadata_ack_does_not_repeat_a_save_or_erase_a_newer_time(self):
        fs = self.fs
        ino = self.create(publish=False)
        fs.setattr(ino, mtime=STAMP, mode=0o600)
        self.interrupt_upload()
        head = fs.api.head("main")
        fs = self.reopen(0)
        self.assertFalse(fs.synchronize())
        self.assertEqual(fs.pin, head)
        ino = fs.lookup(1, "asset")
        fs.write(ino, 2, b"Y")
        fs.setattr(ino, mtime=STAMP)
        self.interrupt_patch(during=lambda: fs.setattr(ino, mtime=-3))
        fs = self.reopen(1)
        self.assertTrue(fs.synchronize())
        self.assertEqual(fs.getattr(fs.lookup(1, "asset"))["mtime"], -3)
        meter = fs.api.json("meter")
        self.assertEqual((meter["patch_bytes"], meter["upload_bytes"]), (1, 8))

    def test_newer_write_supersedes_interrupted_timestamp(self):
        fs = self.fs
        ino = self.create()
        fs.write(ino, 0, b"A")
        fs.setattr(ino, mtime=STAMP)
        self.interrupt_patch(during=lambda: fs.write(ino, 1, b"B"))
        fs.fsync(ino)
        fs = self.reopen(1)
        self.assertTrue(fs.synchronize())
        ino = fs.lookup(1, "asset")
        self.assertNotEqual(fs.getattr(ino)["mtime"], STAMP)
        self.assertEqual(fs.read(ino, 0, 16), b"ABntent")
        self.assertEqual(fs.api.json("meter")["patch_bytes"], 2)

    def test_later_chmod_does_not_replay_a_superseded_time(self):
        fs = self.fs
        ino = self.create(publish=False)
        fs.setattr(ino, mtime=STAMP)
        self.interrupt_upload()
        fs.setattr(ino, mode=0o640)
        peer = self.connect("peer")
        peer.setattr(peer.lookup(1, "asset"), mtime=123)
        fs = self.reopen(1)
        ino = fs.lookup(1, "asset")
        self.assertEqual(fs.getattr(ino)["mtime"], 123)
        self.assertTrue(fs.synchronize())
        self.assertEqual(fs.getattr(ino)["mode"], 0o640)
        self.assertEqual(fs.getattr(ino)["mtime"], 123)
        self.assertEqual(fs.api.json("meter")["upload_bytes"], 7)

    def test_stale_and_scoped_writers_cannot_move_the_reference(self):
        fs = self.fs
        ino = self.create()
        peer = self.connect("peer")
        peer.setattr(peer.lookup(1, "asset"), mtime=STAMP)
        with self.assertRaises(OSError) as stale:
            fs.setattr(ino, mode=0, mtime=0)
        self.assertEqual(stale.exception.errno, errno.EAGAIN)
        fs.refresh()
        self.assertEqual(fs.getattr(ino)["mtime"], STAMP)
        self.assertEqual(fs.getattr(ino)["mode"], 0o644)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(astra_auth.main([
                "add", "--name", "scoped", "--branch", "main", "--subtree", "work",
                "--auth-file", str(self.home / "users.json"), "--output-dir", str(self.home / "keys"),
            ]), 0)
        scoped = self.connect("scoped", "scoped")
        with self.assertRaises(PermissionError):
            scoped.setattr(scoped.lookup(1, "asset"), mtime=0)
        body = {"branch": "main", "base": fs.pin, "message": "test",
                "ops": [{"op": "mkdir", "path": "work"}, timestamp("asset", 1)]}
        with self.assertRaisesRegex(astra.Error, "HTTP 403"):
            scoped.api.json("apply", body)
        self.assertEqual(fs.api.head("main"), fs.pin)

    def test_wire_bounds_and_unsupported_fields_fail_atomically(self):
        fs = self.fs
        ino = self.create()
        for ns in (-(1 << 63), (1 << 63) - 1):
            fs.setattr(ino, mtime=ns)
            self.assertEqual(fs.getattr(ino)["mtime"], ns)
        bad = [True, None, 1.5, "1", -(1 << 63) - 1, 1 << 63]
        for ns in bad:
            if ns is not None:
                with self.assertRaises(OSError):
                    fs.setattr(ino, mtime=ns)
        body = {"branch": "main", "base": fs.pin, "message": "test"}
        for op in (
            *(timestamp("asset", ns) for ns in bad),
            timestamp("asset", 0) | {"mode": 0},
            timestamp("asset", 0) | {"atime": 0},
            {"op": "timestamp", "path": "asset"},
            {"op": "chmod", "path": "asset", "mtime": 0, "mode": 0},
            timestamp("", 0),
        ):
            with self.assertRaisesRegex(astra.Error, "HTTP 400"):
                fs.api.json("apply", body | {"ops": [timestamp("asset", 1), op]})
        with self.assertRaises(astra.Conflict):
            fs.api.json("apply", body | {"ops": [timestamp("asset", 1), timestamp("missing", 2)]})
        self.assertEqual(fs.api.head("main"), fs.pin)


if __name__ == "__main__":
    unittest.main(verbosity=2)
