"""Interrupt the packaged drive backend and its isolated personal gateway.

No kernel mounts are involved. The test child exits without SQLite or Python
cleanup. The restarted helper has to find and reconcile its write-ahead log.
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / "Drive")]
import drive
import test_local

CHILD = """
import os, sys
from pathlib import Path
package, home, stage = sys.argv[1:]
sys.path.insert(0, package)
import drive
from journal import PAGE

access = Path(home) / 'access'
port = int((access / 'port').read_text())
token = (access / 'agent.token').read_text().strip()
api = drive.astra.Gateway.session(f'http://127.0.0.1:{port}', token)
db = drive.journal_folder(Path.cwd(), api, 'main', True)
fs = drive.FileSystem(api, 'main', db)
parent = fs.lookup(1, 'Projects')
if stage == 'upload':
    ino = fs.create(parent, 'new.bin', 0o644)
    fs.write(ino, 0, b'fresh upload')
else:
    ino = fs.lookup(parent, 'scene.bin')
    fs.write(ino, PAGE - 4, b'changed!')
fs.fsync(ino)
if stage == 'local':
    os._exit(61)
if stage == 'rename':
    apply = fs._apply
    def stop_after_move(*args):
        apply(*args)
        os._exit(62)
    fs._apply = stop_after_move
    fs.rename(parent, 'scene.bin', parent, 'final.bin')
else:
    def stop_after_publication(*args):
        if stage == 'next':
            fs.write(ino, PAGE * 2 + 12, b'next')
            fs.fsync(ino)
        if stage == 'mode':
            fs.setattr(ino, mode=0o600)
            fs.fsync(ino)
        os._exit(63)
    fs._acknowledge = stop_after_publication
    fs.synchronize(force=True)
"""


class JournalRestart(test_local.PackagedWorkspace):
    def setUp(self):
        super().setUp()
        self.backend = self.package.parent / "Drive"
        subprocess.run(
            ["bash", HERE.parent / "Drive/package.sh", self.backend],
            cwd=self.root, check=True, timeout=10,
        )
        self.first = self.ready(self.launch())
        self.source = self.root / "scene.bin"
        self.before = bytes(range(256)) * 1701
        self.source.write_bytes(self.before)
        offset = (128 << 10) - 4
        self.after = self.before[:offset] + b"changed!" + self.before[offset + 8:]
        self.cli("push", self.source, "Projects/scene.bin")
        self.base = self.cli("head")

    def interrupt(self, stage, code):
        result = subprocess.run(
            [sys.executable, "-IB", "-c", CHILD, self.backend, self.home, stage],
            cwd=self.root, env={"HOME": str(self.root), "PATH": os.environ["PATH"]},
            capture_output=True, timeout=45, check=False,
        )
        self.assertEqual(result.returncode, code, result.stderr[-500:])
        logs = list((self.root / "Changes").glob("*/writes.sqlite-wal"))
        self.assertEqual(len(logs), 1)
        self.assertGreater(logs[0].stat().st_size, 0)
        meter = json.loads(self.cli("meter"))
        if stage in ("patch", "next", "mode"):
            self.assertEqual(meter["patch_bytes"], 8)
            self.assertEqual(meter["patches"], 1)
            extra = 8
        else:
            extra = len(b"fresh upload") if stage == "upload" else 0
        self.assertEqual(meter["upload_bytes"], len(self.before) + extra)
        # The gateway is our own disposable process. Leave its old port file
        # in place to test atomic replacement and binding by workspace grant.
        self.first.kill()
        self.first.wait(10)
        self.assertTrue(self.port_file.is_file())
        old_port = self.port
        self.second = self.ready(self.launch())
        if self.port == old_port:
            self.stop(self.second)
            self.second = self.ready(self.launch())
        self.assertNotEqual(self.port, old_port)

    def resume(self):
        api = drive.astra.Gateway.session(
            f"http://127.0.0.1:{self.port}", self.token.read_text().strip()
        )
        self.addCleanup(api.close)
        folder = drive.journal_folder(self.root, api, "main", True)
        self.assertTrue((folder / "writes.sqlite-wal").is_file())
        self.assertNotEqual(folder, drive.journal_folder(self.root, api, "main", False))
        self.assertNotEqual(folder, drive.journal_folder(self.root, api, "other", True))
        with contextlib.closing(drive.astra.Gateway.session(
            api.origin, (self.access / "viewer.token").read_text().strip()
        )) as viewer:
            self.assertNotEqual(folder, drive.journal_folder(self.root, viewer, "main", True))
        return contextlib.closing(drive.FileSystem(api, "main", folder, delay=0))

    def test_page_boundary_save_before_publication(self):
        self.interrupt("local", 61)
        self.assertEqual(self.cli("head"), self.base)
        self.assertEqual(self.cli("get", "Projects/scene.bin"), self.before)
        with self.resume() as fs:
            self.assertEqual(fs.status()["pending"], 1)
            self.assertTrue(fs.synchronize(force=True))
            self.assertEqual(fs.status()["pending"], 0)
            self.assertEqual(fs.status()["conflicts"], 0)
        self.assertEqual(self.cli("get", "Projects/scene.bin"), self.after)
        self.stop(self.second)

    def test_peer_won_while_drive_was_down(self):
        self.interrupt("local", 61)
        self.source.write_bytes(b"from peer")
        self.cli("push", self.source, "Projects/scene.bin")
        with self.resume() as fs:
            self.assertTrue(fs.synchronize(force=True))
            self.assertEqual(fs.status()["pending"], 0)
            self.assertEqual(fs.status()["conflicts"], 1)
        names = [r["path"] for r in json.loads(self.cli("ls"))["entries"]
                 if r["path"].startswith("Projects/")]
        self.assertEqual(len(names), 2)
        names.remove("Projects/scene.bin")
        self.assertIn("conflict", names[0])
        self.assertEqual(self.cli("get", "Projects/scene.bin"), b"from peer")
        self.assertEqual(self.cli("get", names[0]), self.after)
        self.stop(self.second)

    def test_move_applied_before_journal_update(self):
        self.interrupt("rename", 62)
        self.assertEqual(self.cli("get", "Projects/final.bin"), self.before)
        with self.resume() as fs:
            self.assertTrue(fs.synchronize(force=True))
            self.assertEqual(fs.status()["pending"], 0)
            self.assertEqual(fs.status()["conflicts"], 0)
        names = {r["path"] for r in json.loads(self.cli("ls"))["entries"]}
        self.assertNotIn("Projects/scene.bin", names)
        self.assertEqual(self.cli("get", "Projects/final.bin"), self.after)
        self.stop(self.second)

    def check_receipt(self, stage, path, body):
        self.interrupt(stage, 63)
        tip = self.cli("head")
        self.assertNotEqual(tip, self.base)
        self.assertEqual(self.cli("get", path), body)
        with self.resume() as fs:
            self.assertFalse(fs.synchronize(force=True))
            self.assertEqual(fs.status()["conflicts"], 0)
            self.assertEqual(fs.status()["pending"], 0)
        self.assertEqual(self.cli("head"), tip)
        self.assertEqual(json.loads(self.cli("meter"))["upload_bytes"], 0)
        self.stop(self.second)

    def test_upload_committed_before_local_ack(self):
        self.check_receipt("upload", "Projects/new.bin", b"fresh upload")

    def test_patch_committed_before_local_ack(self):
        self.check_receipt("patch", "Projects/scene.bin", self.after)

    def test_newer_write_survives_pending_ack(self):
        self.interrupt("next", 63)
        self.assertEqual(self.cli("get", "Projects/scene.bin"), self.after)
        offset = (128 << 10) * 2 + 12
        latest = self.after[:offset] + b"next" + self.after[offset + 4:]
        with self.resume() as fs:
            self.assertEqual(fs.status()["pending"], 1)
            self.assertTrue(fs.synchronize(force=True))
            self.assertEqual(fs.status()["pending"], 0)
            self.assertEqual(fs.status()["conflicts"], 0)
        self.assertEqual(self.cli("get", "Projects/scene.bin"), latest)
        self.assertEqual(json.loads(self.cli("meter"))["upload_bytes"], 4)
        self.stop(self.second)

    def test_newer_permissions_need_no_second_upload(self):
        self.interrupt("mode", 63)
        self.assertEqual(self.cli("get", "Projects/scene.bin"), self.after)
        with self.resume() as fs:
            self.assertEqual(fs.status()["pending"], 1)
            self.assertTrue(fs.synchronize(force=True))
            self.assertEqual(fs.status()["pending"], 0)
        entries = json.loads(self.cli("ls"))["entries"]
        row = next(e for e in entries if e["path"] == "Projects/scene.bin")
        self.assertEqual(row["mode"], 0o600)
        self.assertEqual(self.cli("get", "Projects/scene.bin"), self.after)
        self.assertEqual(json.loads(self.cli("meter"))["upload_bytes"], 0)
        self.stop(self.second)


if __name__ == "__main__":
    unittest.main(verbosity=2)
