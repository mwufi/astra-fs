"""Offline restore drill. Run python3 -IB tests/drill_sync_restore.py [--gate].

The negative control deliberately reconnects a disposable personal folder to an
older store. --gate fails if that replaces the newer acknowledged local bytes.
DRIFT_BIN selects a native local gateway. No R2 account or mounted volume.
"""

import contextlib
import hashlib
import json
import os
import signal
import sqlite3
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "mac/Local"))
import test_offline
from bridges.cloud.staging import Staging
from scripts import astra_gateway

GATE = False


class RestoreDrill(unittest.TestCase):
    def setUp(self):
        self.mac = test_offline.Offline()
        self.addCleanup(self.mac.doCleanups)
        self.mac.setUp()
        self.lab = self.mac.lab
        self.mac.config.update(personal=True, reviewDeletes=True)
        with self.mac.helper() as proc:
            self.mac.config["resumeKey"] = self.mac.wait(proc)["key"]

    def resume(self, pin, phase="ready", **changes):
        with self.mac.helper(commit=pin, **changes) as proc:
            return self.mac.wait(proc, phase)

    def backup(self, *args, status=0):
        result = subprocess.run(
            [sys.executable, "-IB", ROOT / "scripts/astra_backup.py", *args],
            env=self.mac.env, cwd=self.lab.root, capture_output=True, timeout=30,
        )
        self.assertEqual(result.returncode, status, result.stderr)
        if status:
            self.assertIn(b"trusted digest", result.stderr)
        else:
            return json.loads(result.stdout)

    def anchor(self, pin):
        # Record expected heads independently of both backup and manifest output.
        heads = {"main": self.lab.main, "shots": pin}
        raw = json.dumps({"v": 1, "heads": heads}, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(raw.encode()).hexdigest()

    def capture(self, pin):
        self.assertEqual(self.lab.api.head("shots"), pin)
        anchor = self.anchor(pin)
        self.archive = self.lab.root / "archive"
        report = self.backup("create", "--store", self.lab.root / "objects", self.archive)
        self.assertEqual(report["manifest_sha256"], anchor)
        return anchor

    @contextlib.contextmanager
    def restored(self, pin, anchor):
        store = self.lab.root / "recovered"
        self.backup("verify", self.archive, "--expect", anchor)
        self.backup("restore", self.archive, store, "--expect", anchor)
        # Same synthetic identity models an in-place cutover. Only storage and
        # gateway staging change. Never point an actual profile at an old head.
        engine = ["--bin", os.environ["DRIFT_BIN"]] if os.getenv("DRIFT_BIN") else ["--reference"]
        args = astra_gateway.options(engine + [
            "--store", str(store), "--state", str(self.lab.root / "fresh-state"),
            "--auth-file", str(self.lab.root / "clients.json"), "--port", "0",
        ])
        with astra_gateway.serve(args) as server:
            self.assertEqual(server.origin.resolve("shots"), pin)
            self.assertEqual(server.origin.resolve("main"), self.lab.main)
            thread = threading.Thread(target=server.serve_forever, args=(0.02,))
            thread.start()
            try:
                with patch.dict(self.mac.config, origin=f"http://127.0.0.1:{server.server_port}"):
                    yield server
            finally:
                server.shutdown()
                thread.join()

    def test_older_head_with_newer_mac_baseline(self):
        old = self.lab.api.head("shots")
        anchor = self.capture(old)
        note = self.mac.folder / "note.txt"
        note.write_bytes(b"newer")
        current = self.resume(old)["commit"]
        self.assertNotEqual(old, current)
        self.lab.invoke(self.lab.b)
        peer = self.lab.b / note.name
        self.assertEqual(peer.read_bytes(), b"newer")
        self.assertEqual(self.lab.api.head("shots"), current)

        rejected = self.lab.root / "rejected"
        expected = self.anchor(current)
        self.backup("verify", self.archive, "--expect", expected, status=1)
        self.backup("restore", self.archive, rejected, "--expect", expected, status=1)
        self.assertFalse(rejected.exists())
        self.assertEqual(note.read_bytes(), b"newer")

        # Negative control. The old anchor authenticates an old backup but
        # cannot establish freshness for the current working folder.
        with self.restored(old, anchor) as server, self.mac.helper(commit=old) as proc:
            for _ in range(12):
                state = test_offline.receive(proc)
                if state["phase"] in ("history", "ready", "blocked", "changed", "review"):
                    break
            self.assertIn(state["phase"], ("history", "ready", "blocked", "changed", "review"))
            self.assertEqual(state["key"], self.mac.config["resumeKey"])
            self.assertEqual(server.origin.resolve("shots"), old)
            if state["phase"] != "ready":
                self.assertEqual(proc.wait(timeout=10), 0)
        self.assertEqual(self.lab.api.head("shots"), current)
        self.assertEqual(peer.read_bytes(), b"newer")
        self.assertIn(note.read_bytes(), (b"base", b"newer"))
        if note.read_bytes() == b"base" and not state["conflicts"]:
            print("WARNING: stale cutover replaced newer Mac bytes without a conflict.", flush=True)
        if GATE:
            self.assertEqual(note.read_bytes(), b"newer", "stale cutover replaced the Mac baseline")

    def pending(self):
        db, = (self.mac.folder.parent / "state").glob("*.sqlite3")
        with contextlib.closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
            return dict(conn.execute("SELECT key, value FROM state WHERE key GLOB 'U*'"))

    def test_restored_history_without_receipts(self):
        files = {f"file-{i:02}": bytes([i]) for i in range(66)}
        for name, data in files.items():
            (self.mac.folder / name).write_bytes(data)
        arrived, release = threading.Event(), threading.Event()
        complete = Staging._complete
        commits = []

        def hold_last_reply(stage, key, commit):
            complete(stage, key, commit)
            commits.append(commit)
            if len(commits) == len(files):
                arrived.set()
                release.wait(10)
                raise BrokenPipeError("lost final reply")

        with patch.object(Staging, "_complete", hold_last_reply), self.mac.helper(
            expected_exit=-signal.SIGKILL
        ) as proc:
            try:
                self.assertTrue(arrived.wait(30), "last publication did not finish")
            finally:
                proc.kill()
                proc.wait(timeout=5)
                release.set()
        pin = self.lab.api.head("shots")
        history = self.lab.api.json(f"log?ref={pin}&limit=66")["commits"]
        self.assertEqual([c["id"] for c in history], commits[::-1])
        pending = self.pending()
        self.assertEqual(len(pending), len(files))
        anchor = self.capture(pin)
        with self.restored(pin, anchor) as server:
            with patch.object(server.origin, "log", wraps=server.origin.log) as reads:
                for _ in range(2):
                    self.resume(pin, "blocked")
                    self.assertEqual(self.pending(), pending)
                    self.assertEqual(server.origin.resolve("shots"), pin)
            self.assertGreaterEqual(reads.call_count, 2)
            self.assertEqual({c.args for c in reads.call_args_list}, {(pin, 64)})
            self.assertEqual(server.meter["upload_bytes"], 0)
        for name, data in files.items():
            self.assertEqual((self.mac.folder / name).read_bytes(), data)
        # Control with the exact same head and surviving receipts.
        before = self.lab.meter()["upload_bytes"]
        self.assertEqual(self.resume(pin)["commit"], pin)
        self.assertFalse(self.pending())
        self.assertEqual(self.lab.meter()["upload_bytes"], before)
        self.assertEqual(self.lab.api.head("shots"), pin)


if __name__ == "__main__":
    if "--gate" in sys.argv:
        sys.argv.remove("--gate")
        GATE = True
    unittest.main(verbosity=2)
