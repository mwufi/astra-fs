"""Exercise the packaged working copy without Finder, real user files or mounts."""

import contextlib
import json
import os
import platform
import plistlib
import select
import stat
import subprocess
import sys
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT / "tests"))
import test_astra_sync as peer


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
            self.assertEqual(set(row), {"key", "commit", "skipped", "conflicts", "phase"})
            self.assertRegex(row["key"], r"^[0-9a-f]{64}$")
            self.assertRegex(row["commit"], r"^[0-9a-f]{64}$")
            if row["phase"] == phase:
                self.folder = self.home / ".astra-fs/Offline" / row["key"] / "Astra Offline"
                if phase in ("moved", "changed", "space", "blocked"):
                    self.assertEqual(proc.wait(timeout=10), 0)
                return row
            self.assertIn(row["phase"], ("starting", "syncing", "retrying"))
        self.fail("Did not reach " + phase)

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
        plist = (HERE.parent / "Packaging/Info.plist").read_bytes()
        (self.bundle / "Info.plist").write_bytes(plist)
        app = self.bundle / "MacOS" / plistlib.loads(plist)["CFBundleExecutable"]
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
        with self.process([app, self.api.origin, self.home]) as proc:
            report = receive(proc, 55)
            self.assertTrue(report["resumed"])
            samples = report["save_to_commit_ms"]
            self.assertEqual(len(samples), 5)
            # The timer alone takes three seconds. Check the native recursive
            # event path and allow the occasional delayed or dropped event.
            print("save to confirmed commit (ms)", samples, flush=True)
            self.assertLess(sorted(samples)[2], 2000)
            self.assertEqual(proc.wait(timeout=15), 0)
        after = self.api.json("meter")
        self.assertEqual(after["file_bytes"] - before["file_bytes"], 4)
        self.lab.invoke(self.lab.a)
        self.assertEqual((self.lab.a / "note.txt").read_bytes(), b"offline")
        self.assertEqual((self.lab.a / "editor/sequence.txt").read_text(), "save-5-3")
        self.assertEqual((self.lab.a / "large.mp4").stat().st_size, (32 << 20) + 1)
        self.assertFalse(any(self.home.rglob("large.mp4")))
        # The executable never started a mount or a Finder bridge.
        self.assertFalse((self.home / ".astra-fs/Sidebar").exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
