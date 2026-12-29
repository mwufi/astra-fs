"""Disconnect while the real working-folder helper is still reporting a deletion review."""

import platform
import plistlib
import subprocess
import sys
import unittest
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import test_offline


@unittest.skipUnless(sys.platform == "darwin", "headless Mac working-folder integration")
class ReviewDisconnect(unittest.TestCase):
    def test_disconnect_on_review_does_not_rearm_saved_choice(self):
        self.check_reopen("review")

    def test_unknown_review_phase_stays_paused_after_relaunch(self):
        self.check_reopen("unknown")

    def check_reopen(self, phase):
        mac = test_offline.Offline()
        self.addCleanup(mac.doCleanups)
        mac.setUp()
        app = mac.bundle / "MacOS/Review"
        app.parent.mkdir()
        (mac.bundle / "Info.plist").write_bytes(plistlib.dumps({
            "CFBundleIdentifier": "dev.astrafs.synthetic.review." + uuid.uuid4().hex,
            "CFBundleExecutable": app.name, "LSBackgroundOnly": True,
        }))
        sources = [HERE.parent / "App" / f"{name}.swift" for name in
                   ("Helpers", "Offline", "Workspace", "WorkspaceAPI", "R2Account", "FolderClient")]
        subprocess.run(["xcrun", "swiftc", "-swift-version", "5", "-warnings-as-errors",
                        "-parse-as-library", "-target", f"{platform.machine()}-apple-macosx14.0",
                        *sources, HERE / "ReviewDisconnectChecks.swift", "-o", app],
                       check=True, timeout=120)

        def launch(phase):
            with mac.process([app, mac.api.origin, phase]) as proc:
                proc.stdin.write((mac.config["token"] + "\n").encode())
                proc.stdin.close()
                proc.wait(timeout=40)

        launch("bind")
        folder, = (mac.home / ".astra-fs/Offline").glob("*/Astra Offline")
        (folder / "pending.txt").write_bytes(b"unsent")
        note = mac.lab.a / "note.txt"
        note.unlink()
        removed = mac.lab.invoke(mac.lab.a)["commit"]

        # Change only the disposable package. Exercise the real status decoder
        # and monitor when a newer helper reports an unfamiliar review phase.
        script = mac.package / "offline.py"
        if phase == "unknown":
            source = script.read_text()
            marker = "    def report(message):\n"
            self.assertEqual(source.count(marker), 1)
            script.write_text(source.replace(marker, marker + """
        if message["phase"] == "review":
            message = dict(message, phase="unknown-stage")
"""))
        else:
            # The review has flushed. Hold stdout open until Companion.stop closes stdin.
            with script.open("a") as worker:
                worker.write("""
import os, select
from pathlib import Path
if __name__ == "__main__" and select.select([0], [], [], 15)[0] and os.read(0, 1) == b"":
    (Path.home() / "stopped-before-exit").touch()
""")
        launch(phase)
        if phase == "review":
            self.assertTrue((mac.home / "stopped-before-exit").is_file())
        self.assertEqual(mac.api.head("shots"), removed)
        self.assertEqual((folder / "note.txt").read_bytes(), b"base")

        # The peer restores the file. A stale choice could now publish the pending edit.
        note.write_bytes(b"base")
        restored = mac.lab.invoke(mac.lab.a)["commit"]
        launch("reopen")
        self.assertEqual(mac.api.head("shots"), restored)
        self.assertNotIn("work/pending.txt", mac.lab.paths())
        self.assertEqual((folder / "pending.txt").read_bytes(), b"unsent")


if __name__ == "__main__":
    unittest.main(verbosity=2)
