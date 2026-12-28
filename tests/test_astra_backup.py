"""Offline backups, conflicting branches, corrupt history and isolated gateway restores."""

import contextlib
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from reference.driftfs.cache import digest
from reference.driftfs.layout import encode, key
from reference.driftfs.repo import Repo
from scripts import astra_auth, astra_backup, astra_gateway

BIN = Path(os.environ["DRIFT_BIN"]).resolve(strict=True) if os.getenv("DRIFT_BIN") else None
NATIVE = ["--bin", str(BIN)] if BIN else []
BACKUP = ROOT / "scripts/astra_backup.py"


class Backup(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root / "source"
        self.archive = self.root / "offline copy"
        self.fresh = self.root / "restored"
        self.make = ["create", "--store", str(self.source), str(self.archive)]
        self.data = self.root / "files"
        self.data.mkdir()
        (self.data / "left").write_bytes(b"old left")
        (self.data / "right").write_bytes(b"old right")
        self.repo = Repo(self.source)
        self.base = self.repo.push("main", self.data).id

    def cli(self, *args, status=0):
        outcome = subprocess.run(
            [sys.executable, "-I", "-B", BACKUP, *args, *NATIVE],
            cwd=self.root,
            capture_output=True,
            check=False,
            timeout=120,
        )
        self.assertEqual(outcome.returncode, status, outcome.stderr)
        self.assertNotIn(str(self.root).encode(), outcome.stdout + outcome.stderr)
        if status:
            self.assertFalse(outcome.stdout)
            self.assertTrue(outcome.stderr)
            return
        self.assertFalse(outcome.stderr)
        report = json.loads(outcome.stdout)
        self.assertEqual(report["native_audit"], bool(BIN))
        return report

    def in_process(self, status):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(astra_backup.main(self.make), status, err.getvalue())
        self.assertFalse(out.getvalue())
        self.assertNotIn(str(self.root), err.getvalue())
        self.assertFalse(list(self.root.glob(".astra-backup-*")))
        return err.getvalue()

    def extend(self, branch, name, content):
        f = self.root / "next"
        f.write_bytes(content)
        return self.repo.replace(branch, name, f, self.base).id

    def test_exact_heads_both_parents_and_no_private_extras(self):
        self.repo.fork(self.base, "worker")
        left = self.extend("main", "left", b"new left")
        right = self.extend("worker", "right", b"new right")
        tip = self.repo.merge("main", right, left).id
        (self.source / "refs/worker").unlink()
        self.repo.fork(tip, "also-current")
        self.repo.fork(self.base, "old")
        other = self.repo.push("independent", self.data).id
        self.repo.fork(self.base, "forgotten")
        detached = self.extend("forgotten", "left", b"detached")
        (self.source / "refs/forgotten").unlink()
        (self.source / "not-in-store.token").write_bytes(b"not a store object")
        unrelated = b"unrelated"
        self.repo.io.put(key("packs", digest(unrelated)), unrelated)
        report = self.cli(*self.make)
        self.assertEqual((report["branches"], report["commits"]), (4, 5))
        expected = {"main": tip, "also-current": tip, "old": self.base, "independent": other}
        self.assertEqual(
            json.loads((self.archive / "manifest.json").read_text())["heads"], expected
        )
        anchor = report["manifest_sha256"]
        self.assertEqual(anchor, digest((self.archive / "manifest.json").read_bytes()))
        self.source.rename(self.root / "offline")
        self.cli("verify", self.archive, "--expect", anchor)
        restored = self.cli("restore", self.archive, self.fresh, "--expect", anchor)
        self.assertEqual(report["object_bytes"], restored["object_bytes"])
        self.assertEqual(astra_backup.heads(Repo(self.fresh)), expected)
        self.assertFalse((self.fresh / key("commits", detached)).exists())
        self.assertFalse((self.fresh / key("packs", digest(unrelated))).exists())
        self.assertFalse((self.fresh / "not-in-store.token").exists())
        self.assertEqual(
            {entry.name for entry in self.fresh.iterdir()}, {"commits", "packs", "pages", "refs"}
        )
        self.assertEqual(
            {entry.name for entry in self.archive.iterdir()}, {"manifest.json", "store"}
        )
        for directory in (self.archive, self.fresh):
            self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
            for path in directory.rglob("*"):
                self.assertFalse(path.is_symlink())
                self.assertFalse(path.stat().st_mode & 0o077)
        repo = Repo(self.fresh)
        self.assertEqual(repo.snapshot().commit["parents"], [left, right])
        self.assertEqual(repo.snapshot(right).read("right"), b"new right")
        self.assertEqual(repo.snapshot("old").read("right"), b"old right")
        self.assertEqual(repo.snapshot().read("left"), b"new left")
        self.assertEqual(repo.snapshot().read("right"), b"new right")

    def test_changed_head_added_and_deleted_branch(self):
        original = astra_backup.Walk.run

        def run(walk, pins):
            result = original(walk, pins)
            change()
            return result

        with patch.object(astra_backup.Walk, "run", run):
            for change in (
                lambda: self.repo.fork(self.base, "worker"),
                lambda: self.extend("worker", "left", b"next"),
                lambda: (self.source / "refs/worker").unlink(),
                lambda: (self.source / "refs/main").unlink(),
            ):
                self.in_process(3)
                self.assertFalse(self.archive.exists())

    def test_manifest_replacement_does_not_authorize_rollback(self):
        self.extend("main", "left", b"new")
        anchor = self.cli(*self.make)["manifest_sha256"]
        (self.archive / "store/refs/main").write_text(self.base)
        manifest = self.archive / "manifest.json"
        manifest.write_bytes(encode({"v": 1, "heads": {"main": self.base}}))
        self.cli("verify", self.archive, "--expect", anchor, status=1)
        self.cli("restore", self.archive, self.fresh, "--expect", anchor, status=1)
        self.assertFalse(self.fresh.exists())

    def test_corrupt_pack_in_old_history(self):
        pack = next((self.source / "packs").glob("*/*")).relative_to(self.source)
        (self.data / "left").write_bytes(b"new L")
        (self.data / "right").write_bytes(b"new R")
        self.repo.push("main", self.data, base=self.base)
        anchor = self.cli(*self.make)["manifest_sha256"]
        (self.archive / "store" / pack).write_bytes(b"damaged history")
        self.cli("verify", self.archive, "--expect", anchor, status=1)
        self.cli("restore", self.archive, self.fresh, "--expect", anchor, status=1)
        self.assertFalse(self.fresh.exists())
        (self.source / pack).unlink()
        self.cli("create", "--store", self.source, self.fresh, status=1)
        self.assertFalse(self.fresh.exists())

    def test_bad_frame_in_otherwise_hash_valid_graph(self):
        (self.data / "left").write_bytes(b"f" * (1 << 20))
        tip = self.repo.push("main", self.data, base=self.base)
        desc = tip.commit
        page = desc["pages"][0]
        rows = json.loads(zlib.decompress(self.repo.origin("pages", page[1])))
        dict(rows)["left"]["chunks"][0][5][0] = "a" * 64
        data = zlib.compress(encode(rows))
        page[1] = digest(data)
        self.repo.io.put(key("pages", page[1]), data)
        encoded = encode(desc)
        self.repo.io.put(key("commits", digest(encoded)), encoded)
        (self.source / "refs/main").write_text(digest(encoded))
        self.cli(*self.make, status=1)
        self.assertFalse(self.archive.exists())

    def test_exclusive_publication_even_if_destination_appears_late(self):
        install = astra_backup.install

        def race(stage, output):
            output.mkdir(mode=0o700)
            self.inode = output.stat().st_ino
            install(stage, output)

        with patch.object(astra_backup, "install", race):
            self.in_process(1)
        self.assertEqual(self.archive.stat().st_ino, self.inode)
        self.assertEqual(list(self.archive.iterdir()), [])
        self.cli(*self.make, status=1)
        self.cli("create", "--store", self.source, self.source / "nested", status=1)
        self.assertFalse((self.source / "nested").exists())
        self.fresh.symlink_to(self.archive, target_is_directory=True)
        self.cli("create", "--store", self.source, self.fresh, status=1)
        self.assertTrue(self.fresh.is_symlink())
        self.cli("create", "--store", self.source, "s3://example/recovery", status=1)

    def test_bounded_metadata_and_invalid_branch_fail_closed(self):
        for i in range(200):
            (self.data / f"{i:04d}-").mkdir()
        self.repo.push("main", self.data, base=self.base)
        with patch.object(astra_backup, "MAX_METADATA", 4096):
            self.assertIn("metadata exceeds", self.in_process(1))
        self.assertFalse(self.archive.exists())
        (self.source / "refs/link").symlink_to("main")
        self.cli(*self.make, status=1)
        self.assertFalse(self.archive.exists())

    @contextlib.contextmanager
    def gateway(self, store, private, *, initialize=False):
        private.mkdir(mode=0o700)
        tokens = private / "tokens"
        auth = private / "clients.json"
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(
                astra_auth.main(["init", "--auth-file", str(auth), "--output-dir", str(tokens)]), 0
            )
        opts = astra_gateway.options(
            [
                *(NATIVE or ["--reference"]),
                "--store",
                str(store),
                "--state",
                str(private / "state"),
                "--auth-file",
                str(auth),
                "--port",
                "0",
                *(["--init"] if initialize else []),
            ]
        )
        with astra_gateway.serve(opts) as server:
            thread = threading.Thread(target=server.serve_forever, args=(0.05,))
            thread.start()
            try:

                def cli(*args, actor="agent"):
                    env = {
                        "ASTRA_URL": f"http://127.0.0.1:{server.server_port}",
                        "ASTRA_TOKEN_FILE": str(tokens / f"{actor}.token"),
                        "PATH": os.defpath,
                    }
                    return subprocess.run(
                        [sys.executable, "-I", "-B", ROOT / "scripts/astra.py", *args],
                        cwd=self.root,
                        env=env,
                        capture_output=True,
                        check=True,
                        timeout=120,
                    ).stdout

                yield cli
            finally:
                server.shutdown()
                thread.join(timeout=10)

    def test_restore_into_an_independent_gateway(self):
        clip = self.data / "binary"
        clip.write_bytes(bytes(range(256)) * 4096)
        with self.gateway(self.source, self.root / "service") as cli:
            commit = cli("push", clip, "Movies/clip.bin")
            self.assertNotEqual(commit.decode().strip(), self.base)
            cli("fork", "worker")
        anchor = self.cli(*self.make)["manifest_sha256"]
        self.source.rename(self.root / "source-offline")
        self.cli("restore", self.archive, self.fresh, "--expect", anchor)
        with self.gateway(self.fresh, self.root / "recovered") as cli:
            self.assertEqual(cli("head", "worker"), commit)
            data = cli(
                "get", "Movies/clip.bin", "--offset", "900000", "--length", "128", actor="viewer"
            )
            self.assertEqual(data, clip.read_bytes()[900000:900128])
        self.assertFalse(list(self.fresh.rglob("*.token")))
        self.assertFalse(list(self.fresh.rglob("*.db")))

    @unittest.skipUnless(os.getenv("ASTRA_BACKUP_MOTO") == "1", "opt-in loopback Moto")
    def test_readonly_s3_transfer_and_offline_restore(self):
        import gateway_s3

        env = {
            "PATH": str(Path(sys.executable).parent) + os.pathsep + os.defpath,
            "HOME": str(self.root),
            "TMPDIR": str(self.root),
            "LANG": "C.UTF-8",
            "AWS_DEFAULT_REGION": "us-east-1",
            "AWS_ACCESS_KEY_ID": "testing",
            "AWS_SECRET_ACCESS_KEY": "testing",
            "AWS_EC2_METADATA_DISABLED": "true",
            "AWS_CONFIG_FILE": os.devnull,
            "AWS_SHARED_CREDENTIALS_FILE": os.devnull,
            "NO_PROXY": "127.0.0.1",
        }
        clip = self.root / "asset"
        keys = gateway_s3.generate(clip)
        with patch.dict(os.environ, env, clear=True), gateway_s3.emulator() as (meter, _, _):
            with self.gateway(gateway_s3.STORE, self.root / "online", initialize=True) as cli:
                commit = cli("push", clip, gateway_s3.ASSET)
                cli("fork", "worker")
            meter.take()
            result = self.cli("create", "--store", gateway_s3.STORE, self.archive)
            calls = meter.take()
            self.assertTrue(calls)
            self.assertTrue(all(c.method == "GET" for c in calls))
            self.assertCountEqual([c.key for c in calls if c.key.startswith("packs/")], keys)
            for kind in ("commits", "pages", "packs"):
                self.assertEqual(
                    len([c for c in calls if c.key.startswith(kind + "/")]), result[kind]
                )
            self.assertEqual(result["branches"], 2)
        anchor = result["manifest_sha256"]
        self.cli("verify", self.archive, "--expect", anchor)
        self.cli("restore", self.archive, self.fresh, "--expect", anchor)
        with self.gateway(self.fresh, self.root / "offline") as cli:
            self.assertEqual(cli("head", "worker"), commit)
            read = cli(
                "get",
                gateway_s3.ASSET,
                "--offset",
                str(gateway_s3.START),
                "--length",
                "4096",
                actor="viewer",
            )
            with clip.open("rb") as stream:
                stream.seek(gateway_s3.START)
                self.assertEqual(read, stream.read(4096))


if __name__ == "__main__":
    unittest.main()
