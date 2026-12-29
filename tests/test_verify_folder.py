"""Cold native folder comparisons using isolated stores and optional loopback Moto."""

from __future__ import annotations

import errno
import json
import os
import subprocess
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import gateway_s3

from reference.driftfs.cache import digest
from reference.driftfs.layout import FRAME, encode, key
from reference.driftfs.repo import Repo
from scripts import astra_folder

BIN = Path(os.getenv("DRIFT_BIN", ROOT / "drift")).resolve(strict=True)
WORKSPACE = "Projects/node_modules"
MOTO = os.getenv("DRIFT_TEST_MOTO") == "1"


class VerifyFolder(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.store = self.root / "store"
        self.cache = self.root / "unused-cache"
        self.source = self.root / "local copy"
        self.source.mkdir(mode=0o750)
        self.source.chmod(0o750)
        self.env = {
            "PATH": os.environ["PATH"],
            "HOME": str(self.root),
            "DRIFT_STORE": str(self.store),
            "DRIFT_CACHE": str(self.cache),
        }
        self.repo = Repo(self.store)

    def cli(self, *args, success=True):
        result = subprocess.run(
            [BIN, "--stats", "verify-folder", *args],
            capture_output=True,
            cwd=self.root,
            env=self.env,
            stdin=subprocess.DEVNULL,
            check=False,
            timeout=20,
        )
        self.assertEqual(result.returncode, 0 if success else 1, (args, result.stderr))
        self.assertFalse(self.cache.exists())
        if not success:
            self.assertEqual(result.stdout, b"")
            self.assertIn(b"drift", result.stderr)
            return result.stderr
        stats = json.loads(result.stderr)
        self.assertEqual((stats["puts"], stats["put_bytes"], stats["cache_hits"]), (0, 0, 0))
        return json.loads(result.stdout), stats

    def imported(self):
        seed = self.root / "seed"
        seed.mkdir()
        (seed / "keep").write_bytes(b"unrelated")
        self.repo.push("main", seed)
        (self.source / "empty").mkdir()
        (self.source / "zero").touch()
        (self.source / ".bin").mkdir()
        (self.source / "@scope/tool").mkdir(parents=True)
        self.script = self.source / "@scope/tool/run.js"
        self.script.write_bytes(b"console.log(42)\n")
        self.script.chmod(0o755)
        self.link = self.source / ".bin/run"
        self.link.symlink_to("../@scope/tool/run.js")
        self.copy = self.source / "duplicate"
        self.copy.write_bytes(self.script.read_bytes())
        request = {
            "action": "plan",
            "branch": "main",
            "path": WORKSPACE,
            "source": str(self.source),
        }
        plan = astra_folder.run(self.repo, request)
        request.update(action="import", base=plan["base"], manifest=plan["manifest"])
        saved = astra_folder.run(self.repo, request)
        return saved["commit"]

    def test_pinned_import_and_restore_without_mutation(self):
        revision = self.imported()
        destination = self.root / "extracted"
        astra_folder.run(
            self.repo,
            {
                "action": "restore",
                "destination": str(destination),
                "path": WORKSPACE,
                "revision": revision,
            },
        )
        before = {p: p.lstat() for p in self.root.rglob("*")}
        for ref, directory in (("main", self.source), (revision, destination.name)):
            report, _ = self.cli(ref, WORKSPACE, directory)
            self.assertEqual(
                report,
                {
                    "verified": revision,
                    "path": WORKSPACE,
                    "directories": 5,
                    "links": 1,
                    "files": 3,
                    "bytes": 32,
                    "pack_bytes": 16,
                    "pack_reads": 1,
                },
            )
        self.assertEqual(before.keys(), set(self.root.rglob("*")))
        for path, info in before.items():
            after = path.lstat()
            self.assertEqual(
                (info.st_ino, info.st_mode, info.st_mtime_ns, info.st_ctime_ns),
                (after.st_ino, after.st_mode, after.st_mtime_ns, after.st_ctime_ns),
            )
        report, _ = self.cli("main", WORKSPACE + "/empty", self.source / "empty")
        self.assertEqual((report["directories"], report["files"], report["pack_reads"]), (1, 0, 0))

    def test_local_mismatch_and_special_files(self):
        revision = self.imported()

        def reject():
            self.cli(revision, WORKSPACE, self.source, success=False)

        for path in (self.script, self.source / "empty", self.source):
            mode = path.stat().st_mode & 0o777
            path.chmod(mode ^ 0o001)
            reject()
            path.chmod(mode)
        self.script.chmod(0o4755)
        reject()
        self.script.chmod(0o755)
        self.script.write_bytes(b"console.log(43)\n")
        reject()
        self.script.write_bytes(self.copy.read_bytes())
        self.link.unlink()
        self.link.symlink_to("./../@scope/tool/run.js")
        reject()
        self.link.unlink()
        self.link.symlink_to("../@scope/tool/run.js.extra")
        reject()
        self.link.unlink()
        self.link.symlink_to("../@scope/tool/run.js")
        self.cli(revision, WORKSPACE, self.source)
        unexpected = self.source / "unexpected"
        unexpected.mkdir()
        reject()
        unexpected.rmdir()
        (self.source / "empty").rmdir()
        reject()
        (self.source / "empty").mkdir()
        self.copy.unlink()
        reject()
        os.mkfifo(self.copy)
        reject()
        self.copy.unlink()
        self.copy.symlink_to(self.script)
        reject()
        self.copy.unlink()
        self.copy.write_bytes(self.script.read_bytes())
        raw = os.fsencode(self.source) + b"/invalid-\xff"
        try:
            with open(raw, "xb"):
                pass
        except OSError as exc:
            # APFS rejects invalid UTF-8 at creation, before any scan can observe it.
            self.assertEqual(exc.errno, errno.EILSEQ)
        else:
            reject()

    def test_case_only_rename_and_wide_directories(self):
        for i in range(240):
            (self.source / (f"tool-{i:04d}-" + "x" * 155)).touch()
        revision = self.imported()
        report, _ = self.cli(revision, WORKSPACE, self.source)
        self.assertEqual(report["files"], 243)
        temporary = self.copy.rename(self.source / "moved")
        temporary.rename(self.source / "DUPLICATE")
        self.cli(revision, WORKSPACE, self.source, success=False)

    def test_deep_names_through_directory_descriptors(self):
        # The full local name exceeds Darwin PATH_MAX. Every component fits.
        parent = os.open(self.source, os.O_RDONLY | os.O_DIRECTORY)
        try:
            for i in range(12):
                name = str(i) + "n" * 115
                os.mkdir(name, dir_fd=parent)
                child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
                os.close(parent)
                parent = child
            fd = os.open("leaf", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o640, dir_fd=parent)
            with os.fdopen(fd, "wb") as out:
                out.write(b"deep")
            os.symlink("leaf", "link", dir_fd=parent)
            revision = self.imported()
            report, _ = self.cli(revision, WORKSPACE, self.source)
            self.assertEqual((report["files"], report["directories"], report["links"]), (4, 17, 2))
            os.unlink("leaf", dir_fd=parent)
            self.cli(revision, WORKSPACE, self.source, success=False)
        finally:
            os.close(parent)

    def test_no_symlink_parent_or_cross_selection_link(self):
        revision = self.imported()
        alias = self.root / "alias"
        alias.symlink_to(self.root)
        root_link = self.root / "link"
        root_link.symlink_to(self.source)
        for unsafe in (alias / self.source.name, root_link):
            self.cli(revision, WORKSPACE, unsafe, success=False)
        real = self.root / "real"
        (self.source / "@scope").rename(real)
        (self.source / "@scope").symlink_to(real)
        self.cli(revision, WORKSPACE, self.source, success=False)
        raw = self.root / "raw"
        selected = raw / "selected"
        selected.mkdir(parents=True)
        (raw / "sibling").write_bytes(b"outside")
        (selected / "escape").symlink_to("../sibling")
        pin = self.repo.push("unsafe", raw).id
        error = self.cli(pin, "selected", selected, success=False)
        self.assertIn(b"escapes", error)

    def test_argument_and_kind_checks(self):
        revision = self.imported()
        for value in (
            "",
            "..",
            ".",
            "Projects//node_modules",
            "/root",
            WORKSPACE + "/zero",
            WORKSPACE + "/absent",
            WORKSPACE + "/.bin/run",
        ):
            self.cli(revision, value, self.source, success=False)
        self.cli(revision, WORKSPACE, success=False)
        self.cli(revision, WORKSPACE, self.source, "--history", success=False)
        self.cli("absent", WORKSPACE, self.source, success=False)

    def sparse(self, *, bad_frame=False):
        # Two adjacent chunks, a duplicate and one disjoint framed tail. The
        # extra page and unselected object are deliberately absent.
        a, b, c = b"first", b"second", b"z" * (FRAME + 7)
        gap = b"!" * (2 << 20)
        pack = b"skip" + a + b + gap + c
        oid = digest(pack)
        self.pack_key = key("packs", oid)
        self.repo.io.put(self.pack_key, pack)
        self.ranges = [(4, len(a) + len(b)), (len(pack) - len(c), len(c))]
        self.logical = len(a) * 2 + len(b) + len(c)

        def file(name, value):
            offset = pack.index(value)
            frames = [digest(value[:FRAME]), digest(value[FRAME:])] if len(value) > FRAME else []
            if frames and bad_frame:
                frames[-1] = "0" * 64
            loc = [digest(value), len(value), oid, offset, len(pack), frames]
            local = self.source / name
            local.write_bytes(value)
            local.chmod(0o640)
            return [
                "p/deps/" + name,
                {"kind": "file", "mtime": 2, "mode": 0o640, "size": len(value), "chunks": [loc]},
            ]

        directory = {"kind": "dir", "mode": 0o750, "mtime": 1}
        groups = [
            [["", directory], ["p", directory], ["p/deps", directory]],
            [["p/deps.note", directory], file("a", a), file("b", b)],
            [file("duplicate", a), file("尾", c)],
        ]
        pages = []
        self.metadata_bytes = 0
        for group in groups:
            data = zlib.compress(encode(group), 1)
            self.metadata_bytes += len(data)
            self.repo.io.put(key("pages", digest(data)), data)
            pages.append([group[0][0], digest(data)])
        pages.append(["z-unselected", "f" * 64])
        blob = encode(
            {"v": 1, "parents": [], "pages": pages, "nonce": "0" * 32, "message": "", "time_ns": 1}
        )
        self.metadata_bytes += len(blob)
        self.repo.io.put(key("commits", digest(blob)), blob)
        return digest(blob)

    def test_exact_sparse_coverage_and_integrity(self):
        revision = self.sparse()
        report, stats = self.cli(revision, "p/deps", self.source)
        physical = sum(size for _, size in self.ranges)
        self.assertEqual(report["bytes"], self.logical)
        self.assertEqual((report["pack_reads"], report["pack_bytes"]), (2, physical))
        self.assertEqual(stats["gets"], 6)
        self.assertEqual(stats["get_bytes"], self.metadata_bytes + physical)
        pack = self.store / self.pack_key
        with pack.open("r+b") as stream:
            stream.write(b"omit")
        self.cli(revision, "p/deps", self.source)
        with pack.open("r+b") as stream:
            stream.seek(self.ranges[-1][0])
            stream.write(b"bad!")
        self.cli(revision, "p/deps", self.source, success=False)
        pack.unlink()
        self.cli(revision, "p/deps", self.source, success=False)

    def test_validate_remote_frame_hash_even_when_local_chunk_matches(self):
        revision = self.sparse(bad_frame=True)
        error = self.cli(revision, "p/deps", self.source, success=False)
        self.assertIn(b"frame hash mismatch", error)

    @unittest.skipUnless(MOTO, "set DRIFT_TEST_MOTO=1 to use loopback S3")
    def test_cold_ranges_on_wire_and_concurrent_local_edit(self):
        sandbox = dict(
            self.env,
            AWS_ACCESS_KEY_ID="test",
            AWS_SECRET_ACCESS_KEY="test",
            AWS_DEFAULT_REGION="us-east-1",
            AWS_EC2_METADATA_DISABLED="true",
            AWS_CONFIG_FILE=os.devnull,
            AWS_SHARED_CREDENTIALS_FILE=os.devnull,
            DRIFT_S3_BRIDGE=str(ROOT / "store/s3_bridge.py"),
            DRIFT_STORE=gateway_s3.STORE,
        )
        with patch.dict(os.environ, sandbox, clear=True), gateway_s3.emulator() as (meter, _, _):
            self.env = dict(os.environ)
            self.repo = Repo(gateway_s3.STORE)
            revision = self.sparse()
            meter.take()
            report, stats = self.cli(revision, "p/deps", self.source)
            events = meter.take()
            self.assertTrue(all(call.method == "GET" for call in events))
            self.assertEqual(stats["get_bytes"], sum(event.size for event in events))
            packs = [e for e in events if e.key.startswith("packs/")]
            self.assertEqual(
                [(e.span, e.status, e.size) for e in packs],
                [
                    (f"bytes={offset}-{offset + size - 1}", 206, size)
                    for offset, size in self.ranges
                ],
            )
            self.assertEqual(report["pack_bytes"], sum(e.size for e in packs))
            app = meter.app
            changed = []

            def intervene(env, start):
                if "/packs/" in env["PATH_INFO"] and not changed:
                    path = self.source / "a"
                    changed.append(path)
                    before = path.stat()
                    path.write_bytes(b"other")
                    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
                return app(env, start)

            meter.app = intervene
            self.cli(revision, "p/deps", self.source, success=False)
            self.assertTrue(changed)


if __name__ == "__main__":
    unittest.main(verbosity=2)
