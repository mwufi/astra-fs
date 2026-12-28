"""Two real macOS NFS clients, independent journals, one disposable reference gateway.

Run explicitly with "python3 -IB mac/Drive/test_mounted.py --mount". No Finder
automation, privileged operations, user credentials or existing data are used.
"""

from __future__ import annotations

import contextlib
import errno
import io
import os
import plistlib
import random
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parents[1] / "scripts"), str(HERE.parent / "Tests")]
import astra
import nfs
from filesystem import FileSystem
from journal import PAGE
from test_workspace_api import gateway

LIVE = "--mount" in sys.argv and sys.platform == "darwin"
if "--mount" in sys.argv:
    sys.argv.remove("--mount")


@unittest.skipUnless(LIVE, "Run with --mount on macOS to exercise the native client")
class MountedWorkspace(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.home = Path(
            self.stack.enter_context(
                tempfile.TemporaryDirectory(prefix="astra-test-", dir="/private/tmp")
            )
        )
        env = {"HOME": str(self.home), "PATH": "/usr/bin:/bin:/usr/sbin:/sbin"}
        self.port = self.stack.enter_context(gateway(self.home, env, max_upload=128 << 20))
        self.a, self.left = self.connect("left")
        self.b, self.right = self.connect("right")

    def connect(self, name):
        token = (self.home / "tokens/agent.token").read_text().strip()
        api = astra.Gateway.session(f"http://127.0.0.1:{self.port}", token)
        self.stack.callback(api.close)
        fs = FileSystem(api, "main", self.home / name, delay=0)
        self.stack.callback(fs.close)
        # Mount in a separate sibling of all auto-cleaned temp folders. No
        # recursive cleanup may ever descend into a live mounted workspace.
        root = Path(tempfile.mkdtemp(prefix="astra-two-peers-", dir="/private/tmp"))
        point = root / "Astra FS"
        point.mkdir(mode=0o700)
        volume = nfs.Volume(fs, writable=fs.writable)
        self.stack.callback(self.eject, volume, point)
        volume.mount(point)
        self.assertTrue(volume.mounted())
        return fs, point

    def eject(self, volume, point):
        volume.close()
        self.assertIsNone(nfs._mountinfo(point))
        point.rmdir()
        point.parent.rmdir()

    def publish(self, writer, reader):
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertTrue(writer.synchronize(force=True))
        reader.refresh()
        self.assertEqual(reader.pin, writer.pin)
        self.assertEqual(writer.status()["pending"], 0)
        self.assertEqual(writer.status()["conflicts"], 0)

    def eventually(self, check):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                if check():
                    return
            except OSError as exc:
                # A cached pre-rename NFS handle can go stale during refresh.
                if exc.errno not in (errno.ENOENT, errno.ESTALE):
                    raise
            time.sleep(0.1)
        self.fail("The remote change did not become visible in the mounted namespace")

    @staticmethod
    def range(path, offset, length):
        with path.open("rb", buffering=0) as stream:
            return os.pread(stream.fileno(), length, offset)

    def test_macos_copy_preserves_session_metadata_without_publishing_it(self):
        source = self.home / "original.txt"
        source.write_bytes(b"ordinary workspace contents")
        attributes = {
            "com.apple.FinderInfo": b"TEXTttxt" + bytes(24),
            "com.apple.metadata:_kMDItemUserTags": plistlib.dumps(
                ["Review\n3"], fmt=plistlib.FMT_BINARY
            ),
            "com.apple.ResourceFork": b"metadata" * 512,
            "dev.astrafs.fixture": b"private local value",
        }
        for key, value in attributes.items():
            subprocess.run(
                ["/usr/bin/xattr", "-wx", key, value.hex(), source], check=True, timeout=10
            )

        def verify(path):
            self.assertEqual(path.read_bytes(), source.read_bytes())
            for key, expected in attributes.items():
                raw = subprocess.check_output(
                    ["/usr/bin/xattr", "-px", key, path], text=True, timeout=10
                )
                self.assertEqual(bytes.fromhex(raw), expected, key)

        # Exercise the native copy utilities with extended attributes enabled.
        # macOS implements these as companion AppleDouble files over NFSv3.
        for command in (["/bin/cp", "-p"], ["/usr/bin/ditto", "--rsrc", "--extattr"]):
            with self.subTest(copy=command[0]):
                name = Path(command[0]).name
                target = self.left / f"{name}.txt"
                subprocess.run([*command, source, target], check=True, timeout=10)
                verify(target)
                self.assertTrue((self.left / f"._{target.name}").is_file())
                saved = self.left / f"saved-{name}.txt"
                target.rename(saved)
                verify(saved)
                self.assertFalse((self.left / f"._{target.name}").exists())
                returned = self.home / f"returned-{name}.txt"
                subprocess.run([*command, saved, returned], check=True, timeout=10)
                verify(returned)
                self.publish(self.a, self.b)
                self.assertEqual([n for n, _ in self.b.readdir(1)], [saved.name])
                self.assertEqual((self.right / saved.name).read_bytes(), source.read_bytes())
                self.assertEqual(list(self.b.entries), [saved.name])
                saved.unlink()
                self.assertFalse((self.left / f"._{saved.name}").exists())
                self.b.refresh()
                self.assertEqual(self.b.readdir(1), [])

    def test_atomic_save_sparse_patch_and_remote_directory_cleanup(self):
        folder = self.left / "Clips"
        folder.mkdir()
        scene = folder / "scene.blend"
        remote = self.right / "Clips/scene.blend"
        scene.write_bytes(b"old")
        self.publish(self.a, self.b)
        self.eventually(lambda: remote.read_bytes() == b"old")

        # Replace an existing published file like an editor's atomic save.
        payload = random.Random(702).randbytes((8 << 20) + 10913)
        scratch = folder / "editor.tmp"
        with scratch.open("xb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        scratch.replace(scene)
        self.assertFalse(scratch.exists())
        self.publish(self.a, self.b)
        self.eventually(lambda: remote.stat().st_size == len(payload))
        self.assertEqual(
            [name for name in os.listdir(remote.parent) if not name.startswith(".")], [scene.name]
        )

        # Random read and durable partial overwrite on the second mount. Verify
        # that the gateway receives a patch and no full client-side re-download.
        pos = len(payload) - 16422
        changed = b"NEW-PATCH"
        before = self.b.status()["received"]
        with remote.open("rb+", buffering=0) as stream:
            self.assertEqual(os.pread(stream.fileno(), 32, pos), payload[pos : pos + 32])
            self.assertEqual(os.pwrite(stream.fileno(), changed, pos), len(changed))
            os.fsync(stream.fileno())
        with patch.object(self.b.remote, "json", wraps=self.b.remote.json) as requests:
            self.publish(self.b, self.a)
        self.assertIn("patch", [call.args[0] for call in requests.call_args_list])
        received = self.b.status()["received"] - before
        self.assertGreater(received, 0)
        self.assertLessEqual(received, 2 * PAGE)
        self.eventually(lambda: self.range(scene, pos, len(changed)) == changed)
        self.assertEqual(
            scene.read_bytes(), payload[:pos] + changed + payload[pos + len(changed) :]
        )

        # Keep local metadata on the second client while its parent is renamed
        # and deleted elsewhere. Remote refresh must discard orphaned sidecars.
        (remote.parent / ".DS_Store").write_bytes(b"synthetic metadata")
        self.assertEqual(self.b.status()["pending"], 0)
        folder.rename(self.left / "Shots")
        self.b.refresh()
        renamed = self.right / "Shots/scene.blend"
        self.eventually(lambda: not remote.exists() and renamed.is_file())
        self.assertEqual(self.range(renamed, pos, len(changed)), changed)
        (renamed.parent / ".DS_Store").write_bytes(b"more synthetic metadata")
        (self.left / "Shots/scene.blend").unlink()
        (self.left / "Shots").rmdir()
        self.b.refresh()
        self.eventually(lambda: not renamed.parent.exists())
        self.assertEqual(self.b.readdir(1), [])
        self.assertEqual(self.b.status()["pending"], 0)
        self.assertEqual(self.b.status()["conflicts"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
