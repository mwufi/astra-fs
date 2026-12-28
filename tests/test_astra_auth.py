"""Check the single-workspace bearer credential lifecycle without a running gateway."""

import contextlib
import hashlib
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import astra_auth as auth


class Credentials(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.file = self.root / "config/clients.json"
        self.out = self.root / "keys"
        self.cmd("init", "--output-dir", self.out)

    def cmd(self, op, *args, status=0):
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            rc = auth.main([op, "--auth-file", str(self.file), *map(str, args)])
        self.assertEqual(rc, status, errors.getvalue())
        self.assertNotIn("astra_v1_", output.getvalue() + errors.getvalue())
        if status:
            self.assertTrue(errors.getvalue())
            self.assertFalse(output.getvalue())
            return
        self.assertFalse(errors.getvalue())
        return json.loads(output.getvalue())

    def bearer(self, name="viewer", directory=None):
        path = (directory or self.out) / f"{name}.token"
        return "Bearer " + path.read_text().strip()

    def client(self, *args):
        return auth.authenticate(self.file, self.bearer(*args))

    def add(self, name, *args, status=0):
        self.cmd("add", "--name", name, "--output-dir", self.out, *args, status=status)

    def test_init_privacy_and_permissions(self):
        self.assertEqual(stat.S_IMODE(self.out.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(self.file.stat().st_mode), 0o600)
        self.assertNotIn("astra_v1_", self.file.read_text())
        self.assertEqual({p.name for p in self.out.iterdir()}, {"viewer.token", "agent.token"})
        clients = self.cmd("list")
        for name in ("viewer", "agent"):
            file = self.out / f"{name}.token"
            self.assertEqual(stat.S_IMODE(file.stat().st_mode), 0o600)
            client = self.client(name)
            self.assertEqual(client.name, name)
            self.assertEqual(client.id, hashlib.sha256(file.read_bytes().strip()).hexdigest())
            self.assertEqual(client.can_write("main", "renders/final.mp4"), name == "agent")
            self.assertEqual(client.can_fork("any-branch"), name == "agent")
            self.assertNotIn(client.id, json.dumps(clients))
        self.assertNotEqual(self.client("agent").id, self.client("viewer").id)
        self.assertEqual(set(clients[0]), {"name", "branch", "subtree", "allow_fork", "expires_at"})

    def test_headers(self):
        header = self.bearer()
        token = header.split()[1]
        self.assertEqual(auth.authenticate(self.file, "beAreR  " + token), self.client())
        for bad in (
            "",
            None,
            "Bearer",
            "Basic " + token,
            token,
            header + " ",
            header + "\n",
            header + ", " + header,
            "Bearer\t" + token,
            header[:-1],
            "Bearer astra_v1_" + "0" * 64,
            "Bearer " + self.client().id,
        ):
            self.assertIsNone(auth.authenticate(self.file, bad))

    def test_scope_and_invalid_destinations(self):
        self.add("render", "--branch", "clip-01", "--subtree", "out/vid", "--allow-fork")
        worker = self.client("render")
        self.assertTrue(worker.can_fork("clip-01"))
        self.assertTrue(worker.can_write("clip-01", "out/vid"))
        self.assertTrue(worker.can_write("clip-01", "out/vid/猫 + 42.mp4"))
        self.assertFalse(worker.can_write("clip-01", "out/video"))
        self.assertFalse(worker.can_write("clip-01", "out"))
        self.assertFalse(worker.can_write("clip-01", "out/vidéos/猫"))
        self.assertFalse(worker.can_fork("clip-010"))
        self.assertFalse(worker.can_write("main", "out/vid/result"))
        self.add("scoped", "--branch", "main")
        self.assertTrue(self.client("scoped").can_write("main", "ok"))
        self.assertFalse(self.client("scoped").can_fork("main"))
        self.add("reader")
        self.assertFalse(self.client("reader").can_write("main", "ok"))
        self.assertFalse(self.client("reader").can_fork("main"))
        agent = self.client("agent")
        for branch in ("", ".", "*", "main/", "a" * 64, "a" * 129, "main\n", None, []):
            self.assertFalse(agent.can_fork(branch))
            self.assertFalse(agent.can_write(branch, "a"))
        for path in (
            "",
            "/",
            "/x",
            "out/vid/../outside",
            "out/vid/./x",
            "out/vid//x",
            "out/vid/",
            "a\0z",
            "\udcff",
            "é" * 128,
            "xyz/" * 1024 + "x",
            None,
            [],
        ):
            self.assertFalse(agent.can_write("main", path))
            self.assertFalse(worker.can_write("clip-01", path))

    def test_reject_bad_grants_before_publishing(self):
        saved = self.file.read_bytes()
        for flags in (
            ("--subtree", "x"),
            ("--branch", "*"),
            ("--allow-fork",),
            ("--branch", "b" * 64),
            ("--all-branches", "--subtree", "/abs"),
            ("--all-branches", "--subtree", "video/../other"),
            ("--expires-in", "0"),
            ("--expires-in", "-5"),
        ):
            self.add("worker", *flags, status=1)
        self.add("agent", status=1)
        self.add("../overreach", status=1)
        self.assertFalse((self.root / "overreach.token").exists())
        self.assertFalse((self.out / "worker.token").exists())
        self.assertEqual(self.file.read_bytes(), saved)

    def test_rotate_and_revoke_with_no_restart(self):
        self.cmd(
            "grant",
            "--name",
            "a",
            "--output-dir",
            self.out,
            "--branch",
            "prod",
            "--subtree",
            "demo",
            "--allow-fork",
            "--expires-in",
            3600,
        )
        before = self.client("a")
        self.cmd("rotate", "--name", "a", "--output-dir", self.out, status=1)
        self.assertEqual(self.client("a"), before)
        rotated = self.root / "new"
        self.cmd("rotate", "--name", "a", "--output-dir", rotated)
        after = self.client("a", rotated)
        self.assertIsNone(self.client("a"))
        self.assertNotEqual(before.id, after.id)
        self.assertEqual(after.expires_at, before.expires_at)
        self.assertTrue(after.can_write("prod", "demo/movie"))
        self.assertFalse(after.can_write("prod", "another"))
        self.assertTrue(after.can_fork("prod"))
        self.cmd("revoke", "--name", "a")
        self.assertIsNone(self.client("a", rotated))
        self.cmd("revoke", "--name", "a", status=1)
        self.assertIsNotNone(self.client())
        self.cmd("revoke", "--name", "agent")
        self.cmd("revoke", "--name", "viewer")
        self.assertIsNone(self.client())
        self.assertEqual(self.cmd("list"), [])

    def test_expiry_boundary_and_renewal(self):
        with mock.patch.object(auth.time, "time", return_value=1000):
            self.add("timed", "--branch", "main", "--allow-fork", "--expires-in", 30)
            client = self.client("timed")
            self.assertEqual(client.expires_at, 1030)
        with mock.patch.object(auth.time, "time", return_value=1030):
            self.assertIsNone(self.client("timed"))
            self.assertFalse(client.can_write("main", "out"))
            self.assertFalse(client.can_fork("main"))
            fresh = self.root / "reissued"
            self.cmd("rotate", "--name", "timed", "--output-dir", fresh, status=1)
            self.cmd("rotate", "--name", "timed", "--output-dir", fresh, "--expires-in", 120)
            self.assertEqual(self.client("timed", fresh).expires_at, 1150)

    def test_config_tampering(self):
        raw = self.file.read_text()
        for field, replacement in (
            ("branch", "*"),
            ("name", "altered"),
            ("expires_at", 2**62),
            ("proof", "a" * 64),
            ("allow_fork", 1),
            ("subtree", "../x"),
        ):
            config = json.loads(raw)
            config["clients"][0][field] = replacement
            self.file.write_text(json.dumps(config))
            self.assertIsNone(self.client(), field)
        for attr in ("name", "id"):
            config = json.loads(raw)
            config["clients"][1][attr] = config["clients"][0][attr]
            self.file.write_text(json.dumps(config))
            self.assertIsNone(self.client())
        for bad in (
            "{",
            "null",
            "[{}]",
            "[]" * 100,
            "[" * 2000,
            raw.replace('"v": 1', '"v": true'),
            raw.replace('"name": "agent"', '"name": "agent", "name": "agent"'),
            raw.replace('"name": "agent"', '"name": "agent", "other":5'),
            raw + " " * auth.MAX_BYTES,
        ):
            self.file.write_text(bad)
            self.assertIsNone(self.client())
        self.file.write_bytes(b"\xff")
        self.assertIsNone(self.client())

    def test_credential_file_type_and_mode(self):
        self.file.chmod(0o400)
        auth.validate(self.file)
        self.assertIsNotNone(self.client())
        self.file.chmod(0o644)
        with self.assertRaises(ValueError):
            auth.validate(self.file)
        self.assertIsNone(self.client())
        self.file.chmod(0o600)
        orig = self.root / "real"
        self.file.rename(orig)
        self.assertIsNone(self.client())
        self.file.symlink_to(orig)
        self.assertIsNone(self.client())
        self.file.unlink()
        os.link(orig, self.file)
        self.assertIsNone(self.client())
        self.file.unlink()
        os.mkfifo(self.file, 0o600)
        self.assertIsNone(self.client())

    def test_no_clobber_and_failed_update(self):
        before = self.file.read_bytes()
        self.cmd("init", "--output-dir", self.root / "extra", status=1)
        self.assertEqual(before, self.file.read_bytes())
        self.assertFalse((self.root / "extra").exists())
        with mock.patch.object(auth.os, "replace", side_effect=OSError("disk unavailable")):
            self.add("worker", "--branch", "main", status=1)
        self.assertEqual(before, self.file.read_bytes())
        self.assertFalse((self.out / "worker.token").exists())
        self.assertFalse(any(self.file.parent.glob(".astra-auth-*")))
        self.out.chmod(0o755)
        self.add("worker", status=1)
        self.out.chmod(0o700)
        (self.out / "worker.token").symlink_to(self.file)
        self.add("worker", status=1)
        self.assertEqual(self.file.read_bytes(), before)
        self.assertTrue((self.out / "worker.token").is_symlink())

    def test_init_partial_failure_preserves_existing_credentials(self):
        self.file.unlink()
        new = self.root / "new"
        new.mkdir(mode=0o700)
        existing = new / "agent.token"
        existing.write_bytes(b"existing")
        self.cmd("init", "--output-dir", new, status=1)
        self.assertEqual(existing.read_bytes(), b"existing")
        self.assertFalse((new / "viewer.token").exists())
        self.assertFalse(self.file.exists())
        self.file = new / "viewer.token"
        existing.unlink()
        self.cmd("init", "--output-dir", new, status=1)
        self.assertFalse(self.file.exists())
        self.assertFalse(existing.exists())

    def test_parallel_cli_updates_preserve_all_grants(self):
        def grant(name):
            args = [
                sys.executable,
                auth.__file__,
                "add",
                "--auth-file",
                self.file,
                "--output-dir",
                self.out,
                "--name",
                name,
                "--branch",
                name,
            ]
            return subprocess.run(args, check=False, capture_output=True, text=True, timeout=15)

        names = [f"worker-{i}" for i in range(8)]
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(grant, names))
        for result in results:
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn("astra_v1_", result.stdout + result.stderr)
        self.assertEqual(len(self.cmd("list")), len(names) + 2)
        for name in names:
            self.assertTrue(self.client(name).can_write(name, "out"))


if __name__ == "__main__":
    unittest.main()
