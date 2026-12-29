"""Working-folder boundaries with a disposable loopback gateway and a CLI peer."""

import contextlib
import io
import os
import sys
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
import test_astra_sync as peer
from mac.Local import offline


class WorkingFolderScope(unittest.TestCase):
    def setUp(self):
        self.lab = peer.SyncTest()
        self.addCleanup(self.lab.doCleanups)
        self.lab.setUp()
        self.lab.seed()
        self.home = self.lab.root.resolve() / "home"
        self.home.mkdir(mode=0o700)
        self.sync()

    def sync(self, expected="ready"):
        # Run one pass of the Mac helper with the fixture's scoped worker.
        config = dict(origin=self.lab.api.origin, branch="shots", subtree="work",
                      token=Path(self.lab.env["ASTRA_TOKEN_FILE"]).read_text().strip(),
                      personal=False, fileLimit=32 << 20, commit=self.lab.api.head("shots"))
        stop = threading.Event()
        states = []

        def report(state):
            states.append(state)
            if state["phase"] not in ("starting", "syncing"):
                stop.set()

        with contextlib.redirect_stderr(io.StringIO()) as diagnostics:
            offline.run(config, self.home, stop, os.getppid(), report, interval=0)
        self.assertFalse(config["token"] in diagnostics.getvalue(), "worker token in diagnostics")
        self.assertEqual(states[-1]["phase"], expected)
        self.folder = self.home / ".astra-fs/Offline" / states[-1]["key"] / offline.NAME

    def test_peer_removes_project_with_local_only_files(self):
        project = self.lab.a / "project"
        project.mkdir()
        (project / "main.js").write_bytes(b"public")
        self.lab.invoke(self.lab.a)
        self.sync()
        local = self.folder / "project"
        private = [local / ".git/config", local / ".env", local / "build.ToKeN.json"]
        (local / ".git").mkdir()
        for path in private:
            path.write_bytes(b"local only")
        before = self.lab.meter()
        self.sync()
        self.assertEqual(self.lab.meter(), before)
        (project / "main.js").unlink()
        project.rmdir()
        self.lab.invoke(self.lab.a)
        self.sync()
        self.assertFalse((local / "main.js").exists())
        for path in private:
            self.assertEqual(path.read_bytes(), b"local only")
        self.sync()  # A later pass must not resurrect the removed parent.
        self.assertEqual(self.lab.paths(), {"work", "work/note.txt"})

    def test_case_alias_from_independent_creators_blocks_before_transfer(self):
        mine = self.folder / "Render.ts"
        mine.write_bytes(b"local")
        (self.lab.a / "render.ts").write_bytes(b"peer")
        pin = self.lab.invoke(self.lab.a)["commit"]
        before = self.lab.meter()
        self.sync("blocked")
        self.assertEqual(self.lab.meter(), before)
        self.assertEqual(self.lab.api.head("shots"), pin)
        self.assertEqual(mine.read_bytes(), b"local")
        self.lab.invoke(self.lab.b)
        self.assertEqual((self.lab.b / "render.ts").read_bytes(), b"peer")

    def test_visible_link_to_hidden_file_blocks_pending_uploads(self):
        private = self.folder / ".env"
        private.write_bytes(b"local only")
        (self.folder / "note.txt").write_bytes(b"edit")
        exposed = self.folder / "settings.txt"
        before = self.lab.meter()
        for kind in ("hard", "symbolic"):
            with self.subTest(kind=kind):
                if kind == "hard":
                    os.link(private, exposed)
                else:
                    exposed.symlink_to(private.name)
                self.sync("blocked")
                self.assertEqual(self.lab.meter(), before)
                self.assertEqual(private.read_bytes(), b"local only")
                exposed.unlink()
        self.sync()
        self.lab.invoke(self.lab.b)
        self.assertEqual((self.lab.b / "note.txt").read_bytes(), b"edit")
        self.assertEqual(self.lab.paths(), {"work", "work/note.txt"})

    def test_peer_package_link_cannot_replace_local_tool(self):
        def apply(*ops):
            self.lab.api.json("apply", dict(branch="shots", base=self.lab.api.head("shots"),
                                            message="package links", ops=list(ops)))

        apply({"op": "mkdir", "path": "work/node_modules"},
              {"op": "mkdir", "path": "work/node_modules/.bin"},
              {"op": "symlink", "path": "work/node_modules/.bin/run", "target": "../../note.txt"})
        before = self.lab.meter()
        self.sync("blocked")
        self.assertEqual(self.lab.meter(), before)
        self.assertFalse(os.path.lexists(self.folder / "node_modules/.bin"))
        tool = self.folder / "run"
        tool.write_bytes(b"local tool")
        apply({"op": "symlink", "path": "work/run", "target": "node_modules/.bin/run"})
        before = self.lab.meter()
        self.sync("blocked")
        self.assertEqual(self.lab.meter(), before)
        self.assertFalse(tool.is_symlink())
        self.assertEqual(tool.read_bytes(), b"local tool")
        self.assertEqual((self.folder / "note.txt").read_bytes(), b"base")


if __name__ == "__main__":
    unittest.main()
