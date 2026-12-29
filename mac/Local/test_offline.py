"""Exercise the packaged working copy without Finder, real user files or mounts."""

import contextlib
import io
import json
import os
import platform
import plistlib
import select
import shutil
import sqlite3
import stat
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import patch
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT / "tests"))
import test_astra_sync as peer
from bridges.cloud.staging import BLOCK, Staging
from reference.driftfs.store import LocalStore
from scripts import astra_gateway


def receive(process, timeout=20):
    if not select.select([process.stdout], [], [], timeout)[0]:
        raise TimeoutError("No offline status")
    row = process.stdout.readline()
    if not row or b"astra_v1_" in row or len(row) > 8192:
        raise AssertionError("Expected a short, credential-free status report")
    return json.loads(row)


class Offline(unittest.TestCase):
    def setUp(self):
        self.lab = peer.SyncTest()
        self.addCleanup(self.lab.doCleanups)
        self.lab.setUp()
        self.lab.seed()
        self.root = self.lab.root.resolve()
        self.home = self.root / "mac"
        self.home.mkdir(mode=0o700)
        self.env = {"HOME": str(self.home), "CFFIXED_USER_HOME": str(self.home),
                    "PATH": os.environ["PATH"], "TMPDIR": str(self.home), "LANG": "en_US.UTF-8"}
        self.bundle = self.root / "Desktop.app/Contents"
        self.package = self.bundle / "Resources/Workspace"
        subprocess.run(["bash", HERE / "package.sh", self.package], check=True, timeout=10)
        self.api = self.lab.api
        self.config = {
            "origin": self.api.origin, "branch": "shots", "subtree": "work",
            "token": Path(self.lab.env["ASTRA_TOKEN_FILE"]).read_text().strip(),
            "personal": False, "fileLimit": 32 << 20, "commit": self.api.head("shots"),
        }

    @contextlib.contextmanager
    def process(self, args, *, status=0):
        with subprocess.Popen(
            args, cwd=self.root, env=self.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, bufsize=0,
        ) as proc:
            try:
                yield proc
            finally:
                if proc.poll() is None:
                    proc.terminate()
                proc.wait(timeout=15)
                errors = proc.stderr.read()
                self.assertNotIn(b"astra_v1_", errors)
                self.assertEqual(proc.returncode, status, errors[-256:])

    @contextlib.contextmanager
    def helper(self, **changes):
        status = changes.pop("expected_exit", 0)
        args = [sys.executable, "-IB", self.package / "offline.py"]
        with self.process(args, status=status) as proc:
            proc.stdin.write(json.dumps(self.config | changes).encode() + b"\n")
            proc.stdin.close()
            yield proc

    def wait(self, proc, phase="ready"):
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            row = receive(proc)
            expected = {"key", "commit", "skipped", "conflicts", "deferredConflicts", "phase"}
            if phase == "review" and row["phase"] == phase:
                expected.update({"deletesHere", "deletesThere", "reviewKey", "sampleHere", "sampleThere"})
            if row["phase"] == "retrying" and row.get("busyCount", 0) > 0:
                expected.add("busyCount")
            self.assertEqual(set(row), expected)
            self.assertRegex(row["key"], r"^[0-9a-f]{64}$")
            self.assertRegex(row["commit"], r"^[0-9a-f]{64}$")
            if row["phase"] == phase:
                self.folder = self.home / ".astra-fs/Offline" / row["key"] / "Astra Offline"
                if phase in ("moved", "changed", "space", "blocked", "review", "history"):
                    self.assertEqual(proc.wait(timeout=10), 0)
                return row
            self.assertIn(row["phase"], ("starting", "syncing", "retrying"))
        self.fail("Did not reach " + phase)

    @unittest.skipUnless(sys.platform == "darwin", "guarded Mac replacement")
    def test_open_files_are_not_reported_as_size_limits_or_complete(self):
        with self.helper() as proc:
            self.wait(proc)
        name = self.folder / "note.txt"
        (self.lab.a / "note.txt").write_bytes(b"replacement")
        (self.lab.a / "extra.txt").write_bytes(b"other")
        pin = self.lab.invoke(self.lab.a)["commit"]
        with self.helper(commit=pin) as proc:
            with name.open("rb") as reader:
                busy = self.wait(proc, "retrying")
                self.assertEqual((busy["busyCount"], busy["skipped"]), (1, 0))
                self.assertEqual(reader.read(), b"base")
                self.assertEqual((self.folder / "extra.txt").read_bytes(), b"other")
            done = self.wait(proc)
            self.assertNotIn("busyCount", done)
            self.assertEqual(name.read_bytes(), b"replacement")

    def test_restored_branch_pauses_before_changing_offline_folder(self):
        old = self.config["commit"]
        with self.helper() as proc:
            initial = self.wait(proc)
        (self.lab.a / "note.txt").write_bytes(b"newer on Mac")
        (self.lab.a / "extra.txt").write_bytes(b"new file")
        new = self.lab.invoke(self.lab.a)["commit"]
        with self.helper(commit=new, resumeKey=initial["key"]) as proc:
            self.wait(proc)
        self.assertEqual((self.folder / "note.txt").read_bytes(), b"newer on Mac")
        store = LocalStore(self.lab.root / "objects")
        _, tag = store.read_ref("refs/shots")
        store.cas("refs/shots", tag, old.encode("ascii"))
        with self.helper(commit=old, resumeKey=initial["key"]) as proc:
            self.wait(proc, "history")
        self.assertEqual((self.folder / "note.txt").read_bytes(), b"newer on Mac")
        self.assertEqual((self.folder / "extra.txt").read_bytes(), b"new file")

    def test_missing_receipt_after_one_lost_upload_ack_pauses(self):
        self.config["personal"] = True
        with self.helper() as proc:
            initial = self.wait(proc)
        old = self.api.head("shots")
        backup = self.root / "old-objects"
        shutil.copytree(self.lab.root / "objects", backup)
        note = self.folder / "note.txt"
        note.write_bytes(b"newer after attempted commit")
        completed, release = threading.Event(), threading.Event()
        finish = Staging._complete

        def lose_ack(stage, key, commit):
            finish(stage, key, commit)
            completed.set()
            release.wait(10)
            raise BrokenPipeError("synthetic lost acknowledgement")

        with patch.object(Staging, "_complete", lose_ack), self.helper(
            commit=old, resumeKey=initial["key"], expected_exit=-9
        ) as proc:
            try:
                self.assertTrue(completed.wait(15))
            finally:
                proc.kill()
                proc.wait(timeout=5)
                release.set()
        self.assertNotEqual(self.api.head("shots"), old)
        state = self.folder.parent / "state"
        db, = state.glob("*.sqlite3")
        with sqlite3.connect(db) as ledger:
            pending, = ledger.execute("SELECT value FROM state WHERE key='Unote.txt'").fetchone()
        self.assertTrue(json.loads(pending)["commit_attempted"])

        opts = astra_gateway.options([
            "--reference", "--store", str(backup), "--state", str(self.root / "fresh-stage"),
            "--auth-file", str(self.lab.root / "clients.json"), "--port", "0",
        ])
        with astra_gateway.serve(opts) as server:
            thread = threading.Thread(target=server.serve_forever, args=(0.02,))
            thread.start()
            try:
                with patch.dict(self.config, origin=f"http://127.0.0.1:{server.server_port}"):
                    with self.helper(commit=old, resumeKey=initial["key"]) as proc:
                        self.wait(proc, "history")
                with sqlite3.connect(self.root / "fresh-stage/uploads.db") as stage_db:
                    self.assertEqual(stage_db.execute(
                        "SELECT offset, receipt FROM uploads"
                    ).fetchall(), [(0, None)])
            finally:
                server.shutdown()
                thread.join(timeout=5)
        self.assertEqual(note.read_bytes(), b"newer after attempted commit")
        with sqlite3.connect(db) as ledger:
            self.assertIsNotNone(ledger.execute(
                "SELECT value FROM state WHERE key='Unote.txt'"
            ).fetchone())

    @unittest.skipUnless(sys.platform == "darwin", "Mac working folder")
    def test_partial_commit_revision_is_reported_while_render_retries(self):
        with self.helper() as proc:
            first = self.wait(proc)
        base = first["commit"]
        size = 33 << 20
        render = self.folder / "a-render.mov"
        note = self.folder / "note.txt"
        staged = self.folder / ".save"
        staged.write_bytes(b"small edit")
        staged.replace(note)
        previous = Staging.append
        changed = 0

        with render.open("xb", buffering=0) as writer:
            writer.seek(size - 4)
            writer.write(b"tail")
            os.fsync(writer.fileno())

            def change_after_first_block(store, actor, key, offset, payload, digest):
                nonlocal changed
                reply = previous(store, actor, key, offset, payload, digest)
                if len(payload) == BLOCK and offset == 0:
                    changed += 1
                    os.pwrite(writer.fileno(), bytes([changed]), size - 1)
                    os.fsync(writer.fileno())
                return reply

            with patch.object(Staging, "append", change_after_first_block), self.helper(
                commit=base
            ) as proc:
                retry = self.wait(proc, "retrying")
                self.assertGreaterEqual(changed, 4)
                self.assertNotEqual(retry["commit"], base)
                self.assertEqual(retry["commit"], self.api.head("shots"))
                result = io.BytesIO()
                self.api.read(retry["commit"], "work/note.txt", result, len(b"small edit"))
                self.assertEqual(result.getvalue(), b"small edit")
                self.assertNotIn("work/a-render.mov", self.lab.paths())

    def test_local_edits_survive_relaunch_and_conflicts(self):
        with self.helper() as proc:
            self.wait(proc)
            note = self.folder / "note.txt"
            self.assertEqual(note.read_bytes(), b"base")
            self.assertTrue(stat.S_ISREG(note.lstat().st_mode))
            self.assertEqual(stat.S_IMODE(self.folder.stat().st_mode), 0o700)
            self.assertEqual(list(self.folder.iterdir()), [note])
        note.write_text("edited offline")
        (self.lab.a / "note.txt").write_text("from the agent")
        head = self.lab.invoke(self.lab.a)["commit"]
        with self.helper(commit=head) as proc:
            self.assertEqual(self.wait(proc)["conflicts"], 1)
            self.assertEqual(note.read_text(), "from the agent")
            copies = list(self.folder.glob("*conflict*"))
            self.assertEqual([p.read_text() for p in copies], ["edited offline"])
            self.lab.invoke(self.lab.a)
            self.assertEqual((self.lab.a / copies[0].name).read_text(), "edited offline")
        for path in (self.home / ".astra-fs").rglob("*"):
            if path.is_file():
                self.assertNotIn(self.config["token"].encode(), path.read_bytes())

    def test_both_ways_while_open_and_peer_rename(self):
        with self.helper() as proc:
            self.wait(proc)
            note = self.folder / "note.txt"
            saved = self.folder / ".saving"
            saved.write_text("from the Mac")
            saved.replace(note)
            self.wait(proc)
            self.lab.invoke(self.lab.b)
            incoming = self.lab.b / note.name
            self.assertEqual(incoming.read_text(), "from the Mac")
            incoming.rename(self.lab.b / "edit.txt")
            self.lab.invoke(self.lab.b)
            self.wait(proc)
            self.assertFalse(note.exists())
            self.assertEqual((self.folder / "edit.txt").read_text(), "from the Mac")
            (self.folder / "edit.txt").unlink()
            self.wait(proc)
            self.lab.invoke(self.lab.b)
            self.assertFalse((self.lab.b / "edit.txt").exists())

    def test_untrusted_offline_path_does_not_follow_a_link(self):
        outside = self.home / "outside"
        outside.mkdir(mode=0o700)
        (self.home / ".astra-fs").symlink_to(outside)
        with self.helper(expected_exit=1) as proc:
            self.assertEqual(proc.wait(timeout=8), 1)
            self.assertEqual(proc.stdout.read(), b"")
        self.assertEqual(list(outside.iterdir()), [])

    def test_missing_remote_root_does_not_remove_the_copy(self):
        with self.helper() as proc:
            self.wait(proc)
            self.api.json("apply", {"branch": "shots", "base": self.api.head("shots"),
                                    "ops": [{"op": "rename", "path": "work", "to": "moved"}],
                                    "message": "move the remote folder"})
            self.wait(proc, "moved")
            self.assertEqual((self.folder / "note.txt").read_bytes(), b"base")
            self.assertEqual({e["path"] for e in self.api.tree("shots")["entries"]},
                             {"moved", "moved/note.txt"})

    def test_recheck_approval_and_scope_before_copying(self):
        (self.lab.a / "note.txt").write_bytes(b"changed")
        self.lab.invoke(self.lab.a)
        with self.helper() as proc:
            self.wait(proc, "changed")
            self.assertEqual(list(self.folder.iterdir()), [])
        with self.helper(subtree="", commit=self.api.head("shots")) as proc:
            self.wait(proc, "blocked")
            self.assertEqual(list(self.folder.iterdir()), [])

    def test_replaced_directory_and_duplicate_session_fail_closed(self):
        def rejected():
            with self.helper(expected_exit=1) as other:
                self.assertEqual(other.wait(timeout=10), 1)
                self.assertEqual(other.stdout.read(), b"")
        with self.helper() as proc:
            self.wait(proc)
            rejected()
        original = self.folder.with_name("keep")
        self.folder.rename(original)
        rejected()
        self.folder.symlink_to(original)
        rejected()
        self.assertEqual((original / "note.txt").read_bytes(), b"base")

    def test_auto_resume_requires_bound_existing_copy_and_matching_grant(self):
        with self.helper() as proc:
            first = self.wait(proc)
        with self.helper(resumeKey="0" * 64, expected_exit=1) as proc:
            self.assertEqual(proc.wait(timeout=8), 1)
            self.assertEqual(proc.stdout.read(), b"")
        root = self.folder.parent
        saved = root.with_name("saved")
        root.rename(saved)
        with self.helper(resumeKey=first["key"], expected_exit=1) as proc:
            self.assertEqual(proc.wait(timeout=8), 1)
        self.assertFalse(root.exists())
        saved.rename(root)
        state = root / "state"
        ledger, = state.glob("*.sqlite3")
        ledger.rename(state / "missing")
        with self.helper(resumeKey=first["key"], expected_exit=1) as proc:
            self.assertEqual(proc.wait(timeout=8), 1)
        self.assertFalse(ledger.exists())
        self.assertEqual((self.folder / "note.txt").read_bytes(), b"base")

    def test_auto_resume_checks_deletions_on_both_sides_before_applying(self):
        (self.lab.a / "extra").write_bytes(b"remote")
        (self.lab.a / "empty").mkdir()
        head = self.lab.invoke(self.lab.a)["commit"]
        with self.helper(commit=head) as proc:
            first = self.wait(proc)
        (self.folder / "note.txt").unlink()
        (self.folder / "offline").write_bytes(b"pending")
        (self.lab.a / "extra").unlink()
        (self.lab.a / "empty").rmdir()
        (self.lab.a / "new").write_bytes(b"incoming")
        head = self.lab.invoke(self.lab.a)["commit"]
        with self.helper(resumeKey=first["key"], commit=head) as proc:
            review = self.wait(proc, "review")
            self.assertEqual((review["deletesHere"], review["deletesThere"]), (2, 1))
        self.assertEqual(review["sampleHere"], ["empty", "extra"])
        self.assertEqual(review["sampleThere"], ["note.txt"])
        self.assertEqual(self.api.head("shots"), head)
        self.assertEqual((self.folder / "extra").read_bytes(), b"remote")
        self.assertTrue((self.folder / "empty").is_dir())
        self.assertFalse((self.folder / "new").exists())
        with self.helper(commit=head, resumeKey=first["key"], approvedDeletes=review["reviewKey"]) as proc:
            self.wait(proc)
        self.lab.invoke(self.lab.a)
        self.assertEqual((self.lab.a / "offline").read_bytes(), b"pending")
        self.assertEqual((self.folder / "new").read_bytes(), b"incoming")
        self.assertFalse((self.lab.a / "note.txt").exists())
        self.assertFalse((self.folder / "extra").exists())

    def test_review_is_bound_to_paths_even_if_counts_and_remote_pin_stay_equal(self):
        (self.lab.a / "other.txt").write_bytes(b"other")
        head = self.lab.invoke(self.lab.a)["commit"]
        with self.helper(commit=head) as proc:
            key = self.wait(proc)["key"]
        (self.folder / "note.txt").unlink()
        with self.helper(commit=head, reviewDeletes=True) as proc:
            old = self.wait(proc, "review")
        self.assertEqual(old["sampleThere"], ["note.txt"])
        (self.folder / "note.txt").write_bytes(b"base")
        (self.folder / "other.txt").unlink()
        with self.helper(commit=head, resumeKey=key, approvedDeletes=old["reviewKey"]) as proc:
            current = self.wait(proc, "review")
        self.assertEqual(current["sampleThere"], ["other.txt"])
        self.assertNotEqual(current["reviewKey"], old["reviewKey"])
        self.assertEqual(self.api.head("shots"), head)
        self.assertIn("work/other.txt", self.lab.paths())

    def test_auto_resume_accepts_peer_update_and_offline_edit(self):
        with self.helper() as proc:
            first = self.wait(proc)
        (self.folder / "offline").write_bytes(b"pending")
        (self.lab.a / "note.txt").write_bytes(b"peer edit")
        head = self.lab.invoke(self.lab.a)["commit"]
        with self.helper(resumeKey=first["key"], commit=head) as proc:
            state = self.wait(proc)
            self.assertEqual(state["key"], first["key"])
        self.lab.invoke(self.lab.a)
        self.assertEqual((self.lab.a / "offline").read_bytes(), b"pending")
        self.assertEqual((self.folder / "note.txt").read_bytes(), b"peer edit")

    def test_stable_personal_folder_across_ports(self):
        with self.helper(personal=True) as proc:
            self.wait(proc)
            first = self.folder
        with self.helper(personal=True, origin="http://127.0.0.1:1") as proc:
            self.wait(proc, "starting")
            self.assertEqual(first, self.folder)
        with self.helper() as proc:
            self.wait(proc)
            self.assertNotEqual(first, self.folder)

    @unittest.skipUnless(sys.platform == "darwin", "macOS Swift integration")
    def test_desktop_ready_pause_resume_and_branch_switch(self):
        plist = plistlib.loads((HERE.parent / "Packaging/Info.plist").read_bytes())
        plist["CFBundleIdentifier"] = "dev.astrafs.synthetic.offline"
        (self.bundle / "Info.plist").write_bytes(plistlib.dumps(plist))
        app = self.bundle / "MacOS" / plist["CFBundleExecutable"]
        app.parent.mkdir()
        with (self.lab.a / "large.mp4").open("wb") as file:
            file.truncate((32 << 20) + 1)
        self.lab.invoke(self.lab.a)
        before = self.api.json("meter")
        sources = [HERE.parent / "App" / f"{name}.swift"
                   for name in ("Helpers", "Offline", "Workspace", "WorkspaceAPI", "R2Account", "FolderClient")]
        subprocess.run(
            ["xcrun", "swiftc", "-swift-version", "5", "-warnings-as-errors", "-parse-as-library",
             "-target", f"{platform.machine()}-apple-macosx14.0", *sources, HERE / "OfflineChecks.swift",
             "-o", app], check=True, timeout=120,
        )
        previous = Staging.append
        render_writes = 0

        def change_render_after_first_block(store, actor, key, offset, payload, digest):
            nonlocal render_writes
            reply = previous(store, actor, key, offset, payload, digest)
            if offset == 0 and len(payload) == BLOCK:
                files = list(self.home.glob(".astra-fs/Offline/*/Astra Offline/partial-render.mov"))
                if len(files) == 1:
                    render_writes += 1
                    with files[0].open("r+b", buffering=0) as writer:
                        os.pwrite(writer.fileno(), bytes([render_writes]), (33 << 20) - 1)
                        os.fsync(writer.fileno())
            return reply

        with patch.object(Staging, "append", change_render_after_first_block), self.process(
            [app, self.api.origin, self.home]
        ) as proc:
            report = receive(proc, 55)
            self.assertTrue(report["resumed"])
            samples = report["save_to_commit_ms"]
            self.assertEqual(len(samples), 5)
            # The timer alone takes three seconds. Check the native recursive
            # event path and allow the occasional delayed or dropped event.
            print("save to confirmed commit (ms)", samples, flush=True)
            self.assertLess(sorted(samples)[2], 2000)
            self.assertEqual(proc.wait(timeout=15), 0)
        self.assertGreater(render_writes, 0)
        after = self.api.json("meter")
        self.assertEqual(after["file_bytes"] - before["file_bytes"], 4)
        self.lab.invoke(self.lab.a)
        self.assertEqual((self.lab.a / "note.txt").read_bytes(), b"offline")
        self.assertEqual((self.lab.a / "editor/sequence.txt").read_text(), "save-5-3")
        self.assertEqual((self.lab.a / "editor/during-quit.txt").read_text(), "resume me")
        self.assertFalse((self.lab.a / "editor/retire-me.txt").exists())
        self.assertEqual((self.lab.a / "large.mp4").stat().st_size, (32 << 20) + 1)
        self.assertFalse(any(self.home.rglob("large.mp4")))
        # The executable never started a mount or a Finder bridge.
        self.assertFalse((self.home / ".astra-fs/Sidebar").exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
