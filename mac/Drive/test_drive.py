"""End-to-end checks of the Mac app, bundled drive child and Linux sync protocol."""

from __future__ import annotations

import contextlib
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

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path[:0] = [str(HERE), str(ROOT / "scripts"), str(HERE.parent / "Tests")]
import astra
import drive
import nfs
from test_finder_desktop import build
from test_workspace_api import gateway

MOUNT = "--mount" in sys.argv
if MOUNT:
    sys.argv.remove("--mount")
HOME_MOUNT = "--home-mount" in sys.argv
if HOME_MOUNT:
    sys.argv.remove("--home-mount")


def eventually(check, seconds=15):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        try:
            if check():
                return
        except FileNotFoundError:
            pass
        time.sleep(0.15)
    raise AssertionError("Expected the two machines to converge")


def receive(proc):
    if not select.select([proc.stdout], [], [], 45)[0]:
        raise TimeoutError("Desktop did not report its drive")
    data = proc.stdout.readline()
    if not data:
        raise AssertionError("Desktop exited before confirming the drive")
    return data.strip()


@unittest.skipUnless(sys.platform == "darwin", "macOS only")
class Desktop(unittest.TestCase):
    def test_headless_lifecycle(self):
        # Guard the UI's exit handling and shortcut lookup without opening
        # Finder, a real workspace, a helper process or a network volume.
        with tempfile.TemporaryDirectory(prefix="astra-lifecycle-") as temp:
            folder = Path(temp).resolve()
            binary = folder / "checks"
            app = HERE.parent / "App"
            subprocess.run(
                [
                    "xcrun", "swiftc", "-parse-as-library", "-swift-version", "5", "-warnings-as-errors",
                    "-D", "ASTRA_DRIVE_LIFECYCLE_TEST",
                    app / "WorkspaceAPI.swift", app / "Helpers.swift", app / "Offline.swift",
                    app / "Workspace.swift", HERE / "LifecycleChecks.swift", "-o", binary,
                ],
                check=True, timeout=180,
            )
            isolated = os.environ | {"HOME": temp, "CFFIXED_USER_HOME": temp, "TMPDIR": temp}
            result = subprocess.run(
                [binary, folder], env=isolated, cwd=folder, text=True, stdout=subprocess.PIPE, check=True, timeout=15,
            )
            self.assertEqual(result.stdout.strip(), "PASS drive lifecycle")

    @contextlib.contextmanager
    def scratch(self):
        # Never walk a failed mount while cleaning up the fixture.
        if HOME_MOUNT:
            scratch = Path(tempfile.mkdtemp(prefix=".astra-mount-", dir=Path.home())).resolve()
        else:
            scratch = Path(tempfile.mkdtemp(prefix="astra-drive-", dir="/private/tmp")).resolve()
        point = scratch / ".astra-fs/Sidebar/Astra FS/Files"
        try:
            yield scratch, point
        finally:
            eventually(lambda: nfs._mountinfo(point) is None, seconds=35)
            shutil.rmtree(scratch)

    def test_unsafe_drive_and_mixed_workspace(self):
        with self.scratch() as (_, point):
            root = point.parents[2]
            for path in (root, point.parents[1], point.parent, point):
                path.mkdir(mode=0o700)
            marker = point / drive.SHORTCUT
            marker.write_bytes(drive.MARKER)
            marker.chmod(0o600)
            with drive.sidebar(root) as location:
                self.assertEqual(location, point)
                with self.assertRaises(OSError), drive.sidebar(root):
                    self.fail("Duplicate drive acquired a lease")
            outside = point.parent / "outside the drive"
            outside.touch()
            with self.assertRaises(PermissionError), drive.sidebar(root):
                self.fail("Unexpected item in the Favorite")
            outside.unlink()
            extra = point / "my existing files"
            extra.touch()
            with self.assertRaises(PermissionError), drive.sidebar(root):
                self.fail("Drive can hide files")
            extra.unlink()
            marker.rename(extra)
            extra.rename(root / "unrelated")
            marker.symlink_to(root / "unrelated")
            with self.assertRaises(PermissionError), drive.sidebar(root):
                self.fail("Symlink shortcut accepted")
            grant = "astra_v1_" + "b" * 64
            a = astra.Gateway.session("http://127.0.0.1:6010", grant)
            b = astra.Gateway.session("http://127.0.0.1:6011", grant)
            c = astra.Gateway.session("http://127.0.0.1:6010", "astra_v1_" + "c" * 64)
            here = drive.journal_folder(root, a, "main", True)
            self.assertEqual(here, drive.journal_folder(root, b, "main", True))
            self.assertNotEqual(here, drive.journal_folder(root, c, "main", True))
            self.assertNotEqual(here, drive.journal_folder(root, a, "other", True))
            self.assertNotEqual(here, drive.journal_folder(root, a, "main", False))
            self.assertNotEqual(drive.journal_folder(root, a, "main", False),
                                drive.journal_folder(root, b, "main", False))

    @unittest.skipUnless(MOUNT, "pass --mount for two-way desktop integration")
    def test_desktop_two_way(self):
        with self.scratch() as (scratch, point), tempfile.TemporaryDirectory() as temp:
            folder = Path(temp).resolve()
            env = dict(os.environ)
            app = build(folder, env, live=True)
            package = app.parent.parent / "Resources/Drive"
            subprocess.run(["bash", HERE / "package.sh", package], check=True)
            self.assertEqual({p.name for p in package.iterdir()},
                             {"astra.py", "nfs.py", "filesystem.py", "journal.py", "drive.py"})
            # The shipping executable always takes its home from getpwuid.
            # Only this test copy uses the fixture home. Never touch a user drive.
            driver = package / "drive.py"
            text = driver.read_text()
            binding = "home = Path(pwd.getpwuid(os.getuid()).pw_dir)"
            self.assertEqual(text.count(binding), 1)
            driver.write_text(text.replace(binding, f"home = Path({str(scratch)!r})"))
            isolated = env | {"HOME": str(scratch), "CFFIXED_USER_HOME": str(scratch), "TMPDIR": str(scratch)}
            with gateway(folder, env) as port:
                address = f"http://127.0.0.1:{port}"
                with subprocess.Popen(
                    [app, address], env=isolated, cwd=folder,
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0
                ) as process:
                    try:
                        self.assertEqual(json.loads(receive(process)), {"point": str(point)})
                        self.assertEqual(nfs._mountinfo(point).fstype, b"nfs")
                        self.assertNotEqual(nfs._mountinfo(point).flags & 0x100000, 0)
                        self.assertIsNone(nfs._mountinfo(point.parent))
                        self.assertEqual(list(point.iterdir()), [])
                        self.cross_machine(folder, point, address)
                        self.assertEqual(receive(process), b"updated")
                        process.stdin.write(b"history\n")
                        self.assertEqual(receive(process), b"history")
                        self.assertEqual(list(point.iterdir()), [])
                        with self.assertRaises(OSError):
                            (point / "readonly").write_bytes(b"denied")
                        process.stdin.write(b"live\n")
                        self.assertEqual(receive(process), b"live")
                        self.assertEqual((point / "Scenes/final.txt").read_bytes(), b"from agent")
                        subprocess.run(["/sbin/umount", point], check=True, timeout=20)
                        self.assertEqual(process.wait(timeout=20), 0)
                        self.assertEqual((point / drive.SHORTCUT).read_bytes(), drive.MARKER)
                    finally:
                        if process.poll() is None:
                            process.terminate()
                            process.wait(timeout=15)

    def cross_machine(self, folder, point, address):
        machine = folder / "agent-checkout"
        env = dict(os.environ, ASTRA_URL=address, ASTRA_TOKEN_FILE=str(folder / "tokens/agent.token"))

        def sync():
            result = subprocess.run(
                [sys.executable, "-IB", ROOT / "scripts/astra_sync.py", machine,
                 "--branch", "main", "--state-dir", folder / "agent-state", "--once"],
                env=env, cwd=folder, check=True, stdout=subprocess.PIPE, timeout=35,
            )
            return json.loads(result.stdout)

        sync()
        scenes = point / "Scenes"
        scenes.mkdir()
        (scenes / "story.txt").write_bytes(b"from Mac")
        story = machine / "Scenes/story.txt"
        eventually(lambda: sync() and story.is_file())
        self.assertEqual(story.read_bytes(), b"from Mac")
        time.sleep(0.5)
        story.write_bytes(b"from agent")
        sync()
        eventually(lambda: (scenes / "story.txt").read_bytes() == b"from agent")
        story.rename(machine / "Scenes/final.txt")
        sync()
        eventually(lambda: (scenes / "final.txt").read_bytes() == b"from agent")
        self.assertFalse((scenes / "story.txt").exists())
        self.assertFalse(any(p.name.endswith(".astrafile") for p in scenes.iterdir()))


if __name__ == "__main__":
    unittest.main(verbosity=2)
