"""Black-box, descriptor-relative checkout tests for Linux and macOS."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from reference.driftfs.layout import key
from reference.driftfs.repo import Repo

BINARY = Path(os.environ.get("DRIFT_BIN", ROOT / "drift")).resolve()
DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW

# Reuse the real Blood/SDK worker protocol, with local-only object I/O.
# The first pack read deterministically separates creation from data writes.
WORKER = """
import os, sys
from pathlib import Path
sys.path.insert(0, STORE_SCRIPTS)
import s3_bridge
from driftfs.store import LocalStore
class Swap(LocalStore):
    def get(self, key, *args, **kwargs):
        if key.startswith("packs/") and not Path("performed").exists():
            root = Path("parent/out")
            case = os.environ["SWAP"]
            if case == "root":
                root.rename("displaced")
                Path("replacement").rename(root)
            elif case == "parent":
                Path("parent").rename("displaced")
                Path("parent").symlink_to("replacement", target_is_directory=True)
            elif case == "child":
                (root / "pkg").rename("displaced")
                (root / "pkg").symlink_to(Path("replacement/pkg").absolute(),
                                         target_is_directory=True)
            elif case == "directory":
                (root / "pkg").rename("displaced")
                Path("replacement/pkg").rename(root / "pkg")
            elif case == "hardlink":
                (root / "pkg/run").unlink()
                os.link("replacement/pkg/run", root / "pkg/run")
            else:
                raise AssertionError("unknown fixture")
            Path("performed").touch()
        return super().get(key, *args, **kwargs)
s3_bridge.open_store = lambda _uri: Swap("objects")
s3_bridge.serve(sys.argv[1], sys.stdin.buffer, sys.stdout.buffer)
"""


@contextlib.contextmanager
def directory_at(root, components):
    fd = os.open(root, DIRECTORY)
    try:
        for part in components:
            child = os.open(part, DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


@unittest.skipUnless(BINARY.is_file(), "set DRIFT_BIN to the native Blood CLI")
class PortableCheckout(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="checkout-portable-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.store = self.root / "objects"
        self.repo = Repo(self.store)
        self.src = self.root / "input"
        (self.src / "pkg").mkdir(parents=True)
        (self.src / ".bin").mkdir()
        (self.src / "unselected").write_bytes(b"z" * 120000)
        (self.src / "pkg/run").write_bytes(b"#!/bin/sh\necho ok\n")
        (self.src / "pkg/run").chmod(0o751)
        (self.src / ".bin/test").symlink_to("../pkg/run")
        self.pin = self.repo.push("main", self.src).id
        self.env = {
            "PATH": str(Path(sys.executable).parent) + os.pathsep + os.defpath,
            "HOME": str(self.root),
            "TMPDIR": str(self.root),
            "DRIFT_STORE": str(self.store),
            "PYTHONDONTWRITEBYTECODE": "1",
        }

    def checkout(self, dest, *args, status=0):
        p = subprocess.run(
            [BINARY, "--stats", "checkout", self.pin, dest, *args],
            env=self.env,
            cwd=self.root,
            capture_output=True,
            check=False,
            timeout=40,
        )
        self.assertEqual(p.returncode, status, p.stderr)
        if not status:
            self.assertEqual(p.stdout.strip().decode(), self.pin)
            return json.loads(p.stderr.splitlines()[-1])

    def deep_snapshot(self):
        # The snapshot path fits v1. The destination plus that path exceeds
        # both Darwin's 1024-byte and Linux's 4096-byte syscall limits.
        components = [f"d{i:02}" + ("x" * 244) for i in range(16)]
        parent = "/".join(components)
        previous, tag = self.repo._start("main", self.pin)
        rows = {"": previous.entries[""]}
        for i in range(1, len(components) + 1):
            rows["/".join(components[:i])] = previous.entries[""]
        for path, row in previous.entries.items():
            if path:
                rows[parent + "/" + path] = row
        self.pin = self.repo._finish("main", previous, tag, rows, "deep checkout fixture").id
        return components

    def test_destination_itself_can_exceed_host_path_max(self):
        path = self.root
        fd = os.open(path, DIRECTORY)
        try:
            for i in range(20):
                name = f"parent{i}-" + "x" * 217
                os.mkdir(name, 0o700, dir_fd=fd)
                child = os.open(name, DIRECTORY, dir_fd=fd)
                os.close(fd)
                fd = child
                path /= name
            self.assertGreater(len(os.fsencode(path)), 4095)
            self.checkout(path / "out")
            with os.fdopen(os.open("out/pkg/run", os.O_RDONLY, dir_fd=fd), "rb") as f:
                self.assertEqual(f.read(), (self.src / "pkg/run").read_bytes())
        finally:
            os.close(fd)

    def test_checkout_excludes_store_and_private_cache(self):
        cache = self.root / "cache"
        cache.mkdir(mode=0o700)
        namespace = cache / hashlib.sha256(f"\n{self.store}".encode()).hexdigest()
        namespace.mkdir(mode=0o700)
        self.env.update(DRIFT_CACHE=str(cache), DRIFT_CACHE_BYTES="0")
        for base in (self.store, namespace):
            self.checkout(base / "out", status=1)
            alias = base.with_name(base.name.upper())
            if alias.is_dir() and alias.samefile(base):
                self.checkout(alias / "out", status=1)
            self.assertFalse((base / "out").exists())
        namespace.rmdir()
        self.checkout(namespace, status=1)
        self.assertFalse(namespace.exists())
        self.env["DRIFT_CACHE"] = str(self.root / "new/nested")
        self.checkout(self.root / "new", status=1)
        self.assertFalse((self.root / "new").exists())
        self.checkout(self.root / "safe")

    def test_deep_full_and_sparse_package(self):
        parts = self.deep_snapshot()
        for sparse in (False, True):
            with self.subTest(sparse=sparse):
                out = self.root / (("partial-" if sparse else "complete-") + "d" * 205)
                prefix = "/".join(parts)
                self.assertGreater(len(os.fsencode(out / prefix / "pkg/run")), 4095)
                args = ("--only", prefix + "/.bin", "--only", prefix + "/pkg/run") if sparse else ()
                stats = self.checkout(out, *args)
                if sparse:
                    self.assertLess(stats["get_bytes"], 120000)
                with directory_at(out, parts) as fd:
                    self.assertEqual(os.readlink(".bin/test", dir_fd=fd), "../pkg/run")
                    self.assertEqual("unselected" in os.listdir(fd), not sparse)
                    with os.fdopen(
                        os.open("pkg/run", os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd), "rb"
                    ) as f:
                        source = self.src / "pkg/run"
                        self.assertEqual(f.read(), source.read_bytes())
                        info = os.fstat(f.fileno())
                        self.assertEqual(stat.S_IMODE(info.st_mode), 0o751)
                        self.assertEqual(info.st_mtime_ns, source.stat().st_mtime_ns)
                self.assertEqual(out.stat().st_mtime_ns, self.src.stat().st_mtime_ns)

    def test_corrupt_pack_cleans_deep_private_tree(self):
        pack = self.repo.snapshot(self.pin).entry("pkg/run")["chunks"][0][2]
        self.deep_snapshot()
        (self.store / key("packs", pack)).write_bytes(b"damaged")
        out = self.root / ("x" * 200)
        self.checkout(out, status=1)
        self.assertFalse(out.exists())

    def test_existing_destination_and_symlinked_ancestors_rejected(self):
        real = self.root / "real"
        (real / "parent").mkdir(parents=True)
        alias = self.root / "alias"
        alias.symlink_to(real, target_is_directory=True)
        self.checkout(alias / "parent/out", status=1)
        self.assertFalse((real / "parent/out").exists())
        self.checkout(alias, status=1)
        self.assertTrue(alias.is_symlink())
        self.checkout(real, status=1)
        self.assertTrue((real / "parent").is_dir())

    def swap(self, case):
        (self.root / "parent").mkdir()
        target = self.root / "replacement" / ("out/pkg" if case == "parent" else "pkg")
        target.mkdir(parents=True)
        (target / "run").write_bytes(b"unrelated")
        (target / "run").chmod(0o640)
        worker = self.root / "worker.py"
        worker.write_text(WORKER.replace("STORE_SCRIPTS", repr(str(ROOT / "store"))))
        self.env.update(DRIFT_S3_BRIDGE=str(worker), DRIFT_STORE="s3://fixture/objects", SWAP=case)
        self.checkout("parent/out", status=1)
        self.assertTrue((self.root / "performed").is_file())
        if case in ("root", "directory"):
            target = self.root / "parent/out/pkg"
        self.assertEqual((target / "run").read_bytes(), b"unrelated")
        self.assertEqual(stat.S_IMODE((target / "run").stat().st_mode), 0o640)

    def test_renamed_root_preserves_replacement(self):
        self.swap("root")

    def test_renamed_parent_never_redirects_writes_or_cleanup(self):
        self.swap("parent")

    def test_replaced_child_directory_never_redirects_writes(self):
        self.swap("child")

    def test_replaced_real_directory_survives_cleanup(self):
        self.swap("directory")

    def test_hardlink_substitution_never_redirects_writes(self):
        self.swap("hardlink")


if __name__ == "__main__":
    unittest.main()
