"""Synthetic gateway, real notification pipe and controlled offline poll ticks."""

import contextlib
import io
import json
import os
import signal
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path[:0] = [str(HERE), str(ROOT / "tests"), str(ROOT)]

import offline
import test_astra_sync as peer

START, CHANGE, LOST = b"\x02", b"\x01", b"\x00"
TIMER = b""


class QuietPolling(unittest.TestCase):
    def setUp(self):
        self.lab = peer.SyncTest()
        self.addCleanup(self.lab.doCleanups)
        self.lab.setUp()
        self.lab.seed()
        self.home = self.lab.root / "mac"
        self.home.mkdir(mode=0o700)
        self.config = dict(
            origin=self.lab.api.origin, branch="shots", subtree="work", personal=False,
            token=Path(self.lab.env["ASTRA_TOKEN_FILE"]).read_text().strip(),
            fileLimit=32 << 20, commit=self.lab.api.head("shots"), notifyChanges=True,
        )

    def drive(self, *steps, phase="ready", **options):
        # Each step runs after a pass. Simulate only the waits, so the exact
        # number of full scans and network calls is independent of machine speed.
        steps = iter(steps)
        stop = threading.Event()
        read, write = os.pipe()
        scans, requests, statuses = [], [], []
        scan = offline.sync.Folder.scan
        request = offline.astra.Gateway.request

        def observe(folder, *args):
            self.folder = folder
            self.note = folder.work / "note.txt"
            scans.append(len(requests))
            return scan(folder, *args)

        def record(api, method, target, **kwargs):
            if api is not self.lab.api:
                route = target.partition("?")[0]
                if route == "access":
                    requests.append([])
                requests[-1].append(route)
            return request(api, method, target, **kwargs)

        def tick(fds, _write, _errors, interval):
            self.assertEqual(interval, 3)
            step = next(steps, None)
            if step is None:
                stop.set()
                return [], [], []
            data = step() if callable(step) else step
            if data:
                os.write(write, data)
            return (fds if data else []), [], []

        def delay(seconds):
            self.assertIn(seconds, (0.12, 6))

        with (
            contextlib.ExitStack() as stack,
            patch.object(offline, "select", SimpleNamespace(select=tick)),
            patch.object(stop, "wait", delay),
            patch.object(offline.sync.Folder, "scan", observe),
            patch.object(offline.astra.Gateway, "request", record),
        ):
            stack.callback(os.close, read)
            stack.callback(os.close, write)
            config = self.config | {"quietPolling": True} | options
            offline.run(config, self.home, stop, os.getppid(), statuses.append, notify_fd=read)
        self.assertEqual(statuses[-1]["phase"], phase)
        self.assertEqual(list(steps), [])
        return scans, requests

    def test_opt_in_confirmed_watch_and_loss(self):
        for options in ({"quietPolling": False}, {"quietPolling": None}):
            scans, _ = self.drive(START, TIMER, **options)
            self.assertEqual(scans, [1, 2, 3])
        scans, calls = self.drive(TIMER, CHANGE, TIMER, START, TIMER, CHANGE + LOST, TIMER)
        self.assertEqual(scans, [1, 2, 3, 4, 5, 7, 8])
        self.assertEqual(calls[5], ["access", "head"])
        self.assertEqual(calls[7], ["access", "head", "head"])

    def test_silent_watch_misses_edit_for_at_most_three_polls(self):
        def missed():
            self.note.write_bytes(b"lost signal")

        scans, calls = self.drive(START, missed, TIMER, TIMER, TIMER, TIMER)
        self.assertEqual(scans, [1, 2, 6, 7])
        self.assertEqual(calls[2:5], [["access", "head"]] * 3)
        self.lab.invoke(self.lab.b)
        self.assertEqual((self.lab.b / "note.txt").read_bytes(), b"lost signal")

    def test_hot_edits_and_coalesced_events_always_scan(self):
        def save():
            peer.SyncTest.editor_save(self.note, b"one")
            return CHANGE * 10

        def again():
            peer.SyncTest.editor_save(self.note, b"two")
            return CHANGE

        scans, _ = self.drive(START, TIMER, save, again, TIMER)
        self.assertEqual(scans, [1, 2, 4, 5, 6])
        self.lab.invoke(self.lab.b)
        self.assertEqual((self.lab.b / "note.txt").read_bytes(), b"two")

    def test_peer_move_without_signal_pauses_with_local_edit_intact(self):
        def move():
            self.note.write_bytes(b"unsent")
            self.lab.api.json("apply", {
                "branch": "shots", "base": self.config["commit"], "message": "peer rename",
                "ops": [{"op": "rename", "path": "work", "to": "elsewhere"}],
            })

        scans, calls = self.drive(START, move, phase="moved")
        self.assertEqual(scans, [1, 2, 3])
        self.assertEqual(calls[-1], ["access", "head", "tree", "log"])
        self.assertEqual(self.note.read_bytes(), b"unsent")

    def test_revocation_stops_even_a_quiet_poll(self):
        def revoke():
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(peer.astra_auth.main([
                    "revoke", "--name", "worker", "--auth-file", str(self.lab.root / "clients.json")
                ]), 0)

        scans, calls = self.drive(START, revoke, phase="blocked")
        self.assertEqual(scans, [1, 2])
        self.assertEqual(calls[-1], ["access"])

    def test_interrupted_probe_retries_with_full_scan(self):
        fail = False
        head = offline.astra.Gateway.head

        def interrupted(api, branch):
            nonlocal fail
            if fail:
                fail = False
                raise offline.astra.Interrupted("offline")
            return head(api, branch)

        def edit():
            nonlocal fail
            fail = True
            self.note.write_bytes(b"offline")

        with patch.object(offline.astra.Gateway, "head", interrupted):
            scans, _ = self.drive(START, edit)
        self.assertEqual(scans, [1, 2, 4])
        self.lab.invoke(self.lab.b)
        self.assertEqual((self.lab.b / "note.txt").read_bytes(), b"offline")

    def test_pending_receipt_forces_recovery_on_unchanged_head(self):
        def pending():
            ledger = self.folder.ledger
            with ledger.db:
                ledger.put("Unote.txt", {"base": self.config["commit"], "row": ledger.get("Fnote.txt")})

        def recovered():
            self.assertIsNone(self.folder.ledger.get("Unote.txt"))

        scans, _ = self.drive(START, pending, recovered)
        self.assertEqual(scans, [1, 2, 3])

    def test_restart_after_kill_recovers_before_probing(self):
        code = """
import os, signal, sys
sys.path[:0] = sys.argv[1:]
import offline
offline.sync.Folder.commit_install = lambda *args: os.kill(os.getpid(), signal.SIGKILL)
offline.main()
"""
        config = self.config | {"quietPolling": True}
        child = subprocess.run(
            [sys.executable, "-IB", "-c", code, str(HERE), str(ROOT)],
            input=json.dumps(config) + "\n", text=True, capture_output=True, timeout=20,
            env={"HOME": str(self.home), "TMPDIR": str(self.home), "PATH": os.defpath},
        )
        self.assertEqual(child.returncode, -signal.SIGKILL, child.stderr)
        start = json.loads(child.stdout.splitlines()[0])
        stage, = self.home.rglob(".astra-sync-*")
        self.assertEqual((stage / "new").exists(), sys.platform != "darwin")
        self.assertEqual((stage.parent / "note.txt").read_bytes(), b"base")
        scans, _ = self.drive(START, TIMER, resumeKey=start["key"])
        self.assertEqual(scans, [1, 2])
        self.assertFalse(stage.exists())
        self.assertEqual(self.note.read_bytes(), b"base")
        self.assertEqual(self.lab.api.head("shots"), self.config["commit"])


if __name__ == "__main__":
    unittest.main()
