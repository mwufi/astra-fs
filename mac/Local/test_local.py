"""Exercise the actual packaged local helper and agent CLI in temporary storage."""

import hashlib
import http.client
import json
import os
import select
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PACK = Path(__file__).resolve().with_name("package.sh")


class PackagedWorkspace(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.package = self.root / "Astra FS.app/Contents/Resources/Workspace"
        self.home = self.root / "Application Support/Astra FS/Local"
        self.access = self.home / "access"
        self.token = self.access / "agent.token"
        self.port_file = self.access / "port"
        self.sample = self.package / "Tide.mp4"
        subprocess.run(["bash", PACK, self.package], cwd=self.root, check=True, timeout=10)
        self.command = [sys.executable, "-I", "-B", self.package / "local.py", "--home", self.home]

    def manifest(self):
        return {
            p.relative_to(self.package): hashlib.sha256(p.read_bytes()).digest()
            for p in self.package.rglob("*")
            if p.is_file()
        }

    def launch(self):
        process = subprocess.Popen(
            self.command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=self.root,
            env=dict(os.environ, ASTRA_URL="invalid", DRIFT_STORE="invalid"),
        )

        def cleanup():
            if process.poll() is None:
                process.kill()
            process.wait(timeout=10)
            for endpoint in (process.stdin, process.stdout, process.stderr):
                endpoint.close()

        self.addCleanup(cleanup)
        return process

    def ready(self, process, line=None):
        if line is None:
            self.assertTrue(select.select([process.stdout], [], [], 15)[0], "startup timed out")
            line = process.stdout.readline()
        self.assertRegex(line, rb'^\{"port": *[0-9]{1,5}\}\n$')
        self.port = json.loads(line)["port"]
        self.assertEqual(int(self.port_file.read_text()), self.port)
        self.assertTrue(0 < self.port <= 65535)
        for path in (self.home, self.access, self.home / "state", self.home / "objects"):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o700)
        for path in (self.port_file, self.token, self.access / "clients.json"):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        return process

    def stop(self, process, sig=None):
        if sig:
            process.send_signal(sig)
        else:
            process.stdin.close()
        self.assertEqual(process.wait(timeout=3), 0)
        self.assertEqual(process.stdout.read(), b"")
        self.assertEqual(process.stderr.read(), b"")
        self.assertFalse(self.port_file.exists())

    def failed(self):
        result = subprocess.run(
            self.command, input=b"", capture_output=True, timeout=10, check=False
        )
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, b"")
        self.assertEqual(result.stderr, b"Could not open the private local workspace.\n")

    def cli(self, *args):
        result = subprocess.run(
            [sys.executable, "-I", "-B", self.package / "scripts/astra.py", *args],
            cwd=self.root,
            env=dict(
                os.environ,
                ASTRA_BRANCH="main",
                ASTRA_TOKEN_FILE=str(self.token),
                ASTRA_URL=f"http://127.0.0.1:{self.port}",
            ),
            check=True,
            capture_output=True,
            timeout=45,
        )
        return result.stdout


class LocalWorkspace(PackagedWorkspace):
    def test_seed_once_real_multiblock_upload_and_restart(self):
        sample = bytes(range(256)) * 512
        self.sample.write_bytes(sample)
        original = self.manifest()
        child = self.ready(self.launch())
        first = json.loads(self.cli("ls"))
        self.assertEqual(
            {row["path"] for row in first["entries"]},
            {"Getting Started.md", "Movies", "Movies/Tide.mp4", "Projects"},
        )
        guide = self.cli("get", "Getting Started.md")
        self.assertIn(b"ASTRA_URL", guide)
        self.assertIn(b"ASTRA_TOKEN_FILE", guide)
        self.assertNotIn(self.token.read_bytes().strip(), guide)
        self.assertEqual(self.cli("get", "Movies/Tide.mp4"), sample)

        uploaded = self.root / "New scene.bin"
        data = bytes(range(256)) * 32769
        uploaded.write_bytes(data)
        self.cli("push", uploaded, "Projects/Renders/Scene.bin", "-m", "Saved on this Mac")
        replacement = self.root / "new.mp4"
        replacement.write_bytes(b"the user's new version")
        self.cli("push", replacement, "Movies/Tide.mp4")
        head = self.cli("head")
        token_hash = hashlib.sha256(self.token.read_bytes()).digest()
        self.stop(child)
        self.assertEqual(original, self.manifest())
        self.sample.write_bytes(b"new build with a different bundled example")
        child = self.ready(self.launch())
        self.assertEqual(head, self.cli("head"))
        self.assertEqual(token_hash, hashlib.sha256(self.token.read_bytes()).digest())
        self.assertEqual(self.cli("get", "Movies/Tide.mp4"), replacement.read_bytes())
        self.assertEqual(self.cli("get", "Movies/Tide.mp4", "--ref", first["commit"]), sample)
        self.assertEqual(
            self.cli("get", "Projects/Renders/Scene.bin", "--offset", "8388599", "--length", "64"),
            data[8388599:8388663],
        )
        self.assertEqual(self.cli("get", "Projects/Renders/Scene.bin"), data)
        self.stop(child, signal.SIGTERM)

    def test_single_owner_and_close_connections_on_exit(self):
        child = self.ready(self.launch())
        other = self.launch()
        self.assertEqual(other.wait(timeout=5), 1)
        self.assertEqual(other.stdout.read(), b"")
        self.assertEqual(other.stderr.read(), b"This local workspace is already open.\n")
        self.assertEqual(self.port_file.read_text(), f"{self.port}\n")
        self.assertNotIn(b"Tide.mp4", self.cli("ls"))
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(connection.close)
        connection.request("GET", "/v1/tree")
        response = connection.getresponse()
        self.assertEqual(response.status, 401)
        response.read()
        connection.request("GET", "/healthz")
        response = connection.getresponse()
        self.assertEqual(response.status, 200)
        response.read()
        self.assertIsNotNone(connection.sock)
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as idle:
            idle.sendall(b"GET /healthz HTTP/1.1\r\n")
            self.stop(child, signal.SIGINT)
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", self.port), timeout=1)

    def test_interrupted_session_preserves_head(self):
        child = self.ready(self.launch())
        head = self.cli("head")
        child.kill()
        child.wait(timeout=5)
        self.assertTrue(self.port_file.is_file())
        self.assertEqual(child.stderr.read(), b"")
        child = self.ready(self.launch())
        self.assertEqual(head, self.cli("head"))
        self.stop(child)

    def test_competing_first_launches_publish_one_seed(self):
        self.sample.write_bytes(bytes(range(256)) * 4096)
        children = [self.launch() for _ in range(3)]
        ready = []
        for child in children:
            self.assertTrue(select.select([child.stdout], [], [], 15)[0])
            line = child.stdout.readline()
            if line:
                ready.append(self.ready(child, line))
            else:
                self.assertEqual(child.wait(timeout=5), 1)
                self.assertEqual(child.stderr.read(), b"This local workspace is already open.\n")
        self.assertEqual(len(ready), 1)
        self.assertEqual(len(json.loads(self.cli("log"))["commits"]), 1)
        self.assertFalse(list(self.home.parent.glob(".astra-setup-*")))
        self.stop(ready[0])

    def test_refuse_unknown_or_damaged_home(self):
        self.home.mkdir(parents=True, mode=0o700)
        untouched = self.home / "existing"
        untouched.write_bytes(b"preserve")
        self.failed()
        self.assertEqual(list(self.home.iterdir()), [untouched])
        self.assertEqual(untouched.read_bytes(), b"preserve")
        untouched.unlink()
        self.stop(self.ready(self.launch()))
        head = self.home / "objects/refs/main"
        main = head.read_bytes()
        self.token.chmod(0o644)
        self.failed()
        self.token.chmod(0o600)
        self.assertEqual(head.read_bytes(), main)
        head.unlink()
        self.failed()
        self.assertFalse(head.exists())

    def test_gateway_without_linux_overlay_and_spool(self):
        # Mirror the desktop build's exclusions in this isolated workspace.
        for leaf in ("mount.py", "journal.py"):
            (self.package / "reference/driftfs" / leaf).unlink(missing_ok=True)
        child = self.ready(self.launch())
        self.assertIn(b"ASTRA_URL", self.cli("get", "Getting Started.md"))
        self.stop(child)

    def test_package_allowlist_and_no_symlinks(self):
        before = self.manifest()
        for path in before:
            self.assertEqual(path.suffix, ".py")
            self.assertFalse(path.name.startswith("test"))
            self.assertNotIn("__pycache__", path.parts)
        self.assertIn(Path("scripts/astra.py"), before)
        self.assertIn(Path("scripts/astra_video.py"), before)
        self.assertIn(Path("scripts/astra_sync.py"), before)
        self.assertIn(Path("local.py"), before)
        other = self.root / "other"
        other.mkdir(mode=0o700)
        link = self.root / "link"
        link.symlink_to(other)
        for dest in (self.package, link):
            result = subprocess.run(
                ["bash", PACK, dest], capture_output=True, timeout=10, check=False
            )
            self.assertNotEqual(result.returncode, 0)
        self.assertEqual(before, self.manifest())
        self.home.parent.mkdir(parents=True)
        self.home.symlink_to(other)
        self.failed()
        self.assertFalse(list(other.iterdir()))


if __name__ == "__main__":
    unittest.main()
