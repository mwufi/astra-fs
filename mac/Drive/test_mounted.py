"""Two real macOS NFS clients, independent journals, one disposable reference gateway.

Run explicitly with "python3 -IB mac/Drive/test_mounted.py --mount". Set DRIFT_BIN
to a trusted app's Contents/Helpers/drift for native folder checks. No Finder
automation, privileged operations, user credentials or existing data are used.
"""

from __future__ import annotations

import contextlib
import errno
import io
import json
import os
import plistlib
import random
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path[:0] = [str(HERE), str(ROOT / "scripts"), str(HERE.parent / "Tests"), str(ROOT)]
import astra
import nfs
from filesystem import FileSystem
from journal import PAGE
from reference.driftfs.repo import Repo
from scripts import astra_folder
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

    def test_identical_recreation_preserves_the_mounted_draft(self):
        # A slow editor can miss the entire lifetime of the missing name.
        name = "Waterfall.blend"
        a, b = self.left / name, self.right / name
        original, updated = b"original scene", b"edited locally"
        a.write_bytes(original)
        self.publish(self.a, self.b)
        self.eventually(lambda: b.read_bytes() == original)
        with b.open("r+b", buffering=0) as saved:
            self.assertEqual(saved.write(updated), len(updated))
            os.fsync(saved.fileno())
        self.assertEqual(self.b.status()["pending"], 1)
        # macOS can publish a separate SETATTR before the first dirty write.
        self.a.refresh()
        a.unlink()
        a.write_bytes(original)
        self.publish(self.a, self.b)
        self.assertEqual(self.b.status()["conflicts"], 1)
        names = [p for p in self.b.paths if p.startswith("Waterfall (conflict ")]
        self.assertEqual(len(names), 1)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertTrue(self.b.synchronize(force=True))
        self.a.refresh()
        self.eventually(lambda: (self.left / names[0]).read_bytes() == updated)
        self.eventually(lambda: a.read_bytes() == original and b.read_bytes() == original)
        self.assertEqual(self.b.status()["pending"], 0)

    def test_node_modules_refresh_edit_and_restore(self):
        # Start both kernel clients before publishing, as when a remote agent
        # adds a package to an already-open Finder workspace.
        for point in (self.left, self.right):
            self.assertTrue(nfs._mountinfo(point).flags & 0x4, "missing Darwin MNT_NOEXEC")
        binary = os.environ.get("DRIFT_BIN")
        native = Path(binary).resolve(strict=True) if binary else None
        node = shutil.which("node")
        env = {"HOME": str(self.home), "TMPDIR": str(self.home), "PATH": "/usr/bin:/bin"}
        store = self.home / "objects"
        repo = Repo(store)
        path = "Projects/demo/node_modules"
        name = "@astra-test/mounted"
        target = f"../{name}/cli.js"
        source = self.home / "incoming/node_modules"
        package = source / name
        package.mkdir(parents=True)
        (source / ".bin").mkdir()
        (source / ".bin/demo").symlink_to(target)
        metadata = {"name": name, "main": "data.json", "bin": {"demo": "cli.js"}}
        (package / "package.json").write_text(json.dumps(metadata))
        cli = package / "cli.js"
        cli.write_bytes(b"#!/usr/bin/env node\n// Synthetic executable fixture.\n")
        cli.chmod(0o755)
        initial = b'{"revision":"before"}'
        remote = b'{"revision":"remote"}'
        edited = b'{"revision":"finder"}'
        (package / "data.json").write_bytes(initial)

        def folder(action, **fields):
            return astra_folder.run(repo, dict(action=action, path=path, **fields), native=native)

        args = dict(branch="main", source=str(source))
        plan = folder("plan", **args)
        self.assertEqual(plan["links"], 1)
        self.assertEqual(plan["base"], self.a.pin)
        first = folder("import", **args, base=plan["base"], manifest=plan["manifest"])["commit"]
        for peer in (self.a, self.b):
            peer.refresh()
            self.assertEqual(peer.pin, first)

        def check(modules, expected, *, mounted=False):
            data = modules / name / "data.json"
            self.eventually(lambda: data.read_bytes() == expected)
            link = modules / ".bin/demo"
            self.assertEqual(os.readlink(link), target)
            self.assertTrue(link.samefile(modules / name / "cli.js"))
            self.assertEqual(link.read_bytes(), cli.read_bytes())
            # The private NFS export masks group and other permissions.
            self.assertEqual(stat.S_IMODE(link.stat().st_mode), 0o700 if mounted else 0o755)
            if node:
                # Load only the generated JSON by package name. The resolver must
                # stay on this exact mount. Never invoke .bin or a package script.
                script = """
                    const [entry, name, expected] = process.argv.slice(1);
                    const load = require('node:module').createRequire(entry);
                    if (load.resolve(name) !== expected) throw Error('unexpected module location');
                    process.stdout.write(JSON.stringify(load(name)));
                """
                result = subprocess.check_output(
                    [
                        node, "--no-global-search-paths", "--no-addons", "-e", script,
                        modules.parent / "app.cjs", name, data,
                    ],
                    cwd=self.home, env=env, stdin=subprocess.DEVNULL, timeout=15,
                )
                self.assertEqual(json.loads(result), json.loads(expected))

        left, right = self.left / path, self.right / path
        check(left, initial, mounted=True)
        check(right, initial, mounted=True)
        # Equal-length changes force the reader to notice fresh content even
        # when its cached size and the executable link are both unchanged.
        for modules, writer, reader, other, value in (
            (right, self.b, self.a, left, remote),
            (left, self.a, self.b, right, edited),
        ):
            self.assertEqual(len(value), len(initial))
            with (modules / name / "data.json").open("r+b", buffering=0) as stream:
                self.assertEqual(os.pwrite(stream.fileno(), value, 0), len(value))
                os.fsync(stream.fileno())
            self.publish(writer, reader)
            check(other, value, mounted=True)

        tip = self.a.pin
        self.assertNotEqual(tip, first)
        restored = self.home / "restored/node_modules"
        restored.parent.mkdir()
        recovered = folder("restore", destination=str(restored), revision=tip)
        self.assertNotEqual(recovered["manifest"], plan["manifest"])
        check(restored, edited)
        for directory, revision, expected in ((restored, tip, recovered), (source, first, plan)):
            verified = folder("verify", source=str(directory), revision=revision)
            self.assertEqual(verified["manifest"], expected["manifest"])
        fresh = self.home / "checkout"
        if native:
            saved = subprocess.check_output(
                [native, "--store", store, "checkout", tip, fresh],
                env=env, cwd=self.home, stdin=subprocess.DEVNULL, timeout=30, text=True,
            )
            self.assertEqual(saved.strip(), tip)
        else:
            Repo(store).snapshot(tip).checkout(fresh)
        check(fresh / path, edited)
        if not node:
            with self.subTest(loader="Node"):
                self.skipTest("Node is unavailable for the JSON-only package loader")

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
