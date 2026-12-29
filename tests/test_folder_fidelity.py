"""Offline v1 folder fidelity checks. Set DRIFT_BIN for the desktop Blood path."""

from __future__ import annotations

import os
import plistlib
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from reference.driftfs.repo import Repo
from scripts import astra_folder as folder

MAC = sys.platform == "darwin"
TREE = "Projects/node_modules"


class FolderFidelity(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.source = self.root / "source"
        self.destination = self.root / "restored"
        self.private = self.root / "Privaté"
        seed = self.root / "seed"
        for directory in (seed, self.source, self.private):
            directory.mkdir()
        (seed / "keep").write_bytes(b"unchanged")
        self.repo = Repo(self.root / "store", self.root / "cache", workers=1)
        self.base = self.repo.push("main", seed).id
        binary = os.getenv("DRIFT_BIN")
        self.native = Path(binary).resolve(strict=True) if binary else None

    def call(self, action, *, progress=None, **fields):
        request = dict(action=action, path=TREE)
        if action in ("plan", "import"):
            request["branch"] = "main"
        request["destination" if action == "restore" else "source"] = str(
            self.destination if action == "restore" else self.source
        )
        request.update(fields)
        return folder.run(
            self.repo, request, progress, private_roots=[self.private], native=self.native
        )

    def publish(self):
        plan = self.call("plan")
        result = self.call("import", base=plan["base"], manifest=plan["manifest"])
        self.assertEqual(result["manifest"], plan["manifest"])
        self.assertEqual(self.repo.snapshot().read("keep"), b"unchanged")
        return result

    def roundtrip(self):
        saved = self.publish()
        pin = saved["commit"]
        for action, fields in (
            ("verify", {}),
            ("restore", {}),
            ("verify", {"source": str(self.destination)}),
        ):
            receipt = self.call(action, revision=pin, **fields)
            self.assertEqual(receipt, dict(saved, action=action))
        return saved

    def test_contained_links_and_independent_hard_link_copies(self):
        tool = self.source / "pkg/cli.js"
        tool.parent.mkdir()
        tool.parent.chmod(0o750)
        tool.write_bytes(b"tool")
        tool.chmod(0o751)
        os.link(tool, self.source / ".hidden")
        (self.source / ".bin").mkdir()
        targets = {".bin/run": "../pkg/cli.js", "missing": "./absent", "cycle": "./cycle"}
        for name, target in targets.items():
            (self.source / name).symlink_to(target)
        for entry in (tool, tool.parent):
            os.utime(entry, ns=(1_700_000_000_123_456_789,) * 2)

        saved = self.roundtrip()
        self.assertEqual((saved["files"], saved["links"], saved["bytes"]), (2, 3, 8))
        for name, target in targets.items():
            self.assertEqual(os.readlink(self.destination / name), target)
        for entry in (tool, tool.parent):
            restored = self.destination / entry.relative_to(self.source)
            self.assertEqual(restored.stat().st_mode, entry.stat().st_mode)
            self.assertEqual(restored.stat().st_mtime_ns, entry.stat().st_mtime_ns)
        copy = self.destination / ".hidden"
        self.assertFalse(copy.samefile(self.destination / "pkg/cli.js"))
        copy.write_bytes(b"edited")
        self.assertEqual((self.destination / ".bin/run").read_bytes(), b"tool")
        self.assertTrue(tool.samefile(self.source / ".hidden"))
        self.assertEqual(tool.read_bytes(), b"tool")

    def assert_preflight_rejects(self, plan, reason):
        before = set((self.root / "store").rglob("*"))
        approved = dict(base=self.base, manifest=plan["manifest"])
        for action, fields in (("plan", {}), ("import", approved)):
            with (
                self.subTest(action=action, reason=reason),
                patch.object(folder.astra, "regular") as opened,
                patch.object(folder, "_native_command") as launched,
            ):
                with self.assertRaisesRegex(folder.FolderError, reason) as error:
                    self.call(action, **fields)
                opened.assert_not_called()
                launched.assert_not_called()
                self.assertNotIn(str(self.root), str(error.exception))
                self.assertEqual(self.repo.head("main")[0], self.base)
                self.assertEqual(set((self.root / "store").rglob("*")), before)

    def test_private_hard_link_boundary(self):
        # Even the first ordinary file must wait for a complete inode census.
        (self.source / "first").write_bytes(b"safe")
        aliases = [self.source / "last", self.source / "other"]
        for alias in aliases:
            alias.write_bytes(b"marker")
        plan = self.call("plan")
        marker = self.private / "synthetic"
        marker.write_bytes(b"marker")
        for alias in aliases:
            alias.unlink()
            os.link(marker, alias)
        self.assert_preflight_rejects(plan, "hard link")
        self.assertEqual(marker.read_bytes(), b"marker")
        self.assertTrue(all(marker.samefile(alias) for alias in aliases))

    def test_link_added_at_upload_start_cannot_publish(self):
        source = self.source / "data"
        source.write_bytes(b"tested")
        plan = self.call("plan")
        marker = self.private / "synthetic"
        before = set((self.root / "store/packs").rglob("*"))

        def link(event):
            if event["phase"] == "upload" and not marker.exists():
                os.link(source, marker)

        with self.assertRaisesRegex(folder.FolderError, "hard link|source changed"):
            self.call("import", base=self.base, manifest=plan["manifest"], progress=link)
        self.assertTrue(marker.samefile(source))
        self.assertEqual(self.repo.head("main")[0], self.base)
        self.assertEqual(set((self.root / "store/packs").rglob("*")), before)

    def test_reject_unsupported_entries_before_upload_even_after_review(self):
        (self.source / ".bin").mkdir()
        tool = self.source / "tool"
        tool.write_bytes(b"tool")
        plan = self.call("plan")
        item = self.source / ".bin/run"

        def reject(reason):
            self.assert_preflight_rejects(plan, reason)
            item.unlink()

        for target in (str(tool), "../../outside", "../pkg/../tool"):
            item.symlink_to(target)
            reject("escape")
        os.mkfifo(item)
        reject("unsupported")
        # A relative name keeps the Unix socket address short even under a deep TMPDIR.
        bind = "import socket\nwith socket.socket(socket.AF_UNIX) as sock: sock.bind('run')"
        subprocess.run([sys.executable, "-IB", "-c", bind], cwd=item.parent, check=True)
        reject("unsupported")
        item.touch()
        item.chmod(0o4755)
        reject("permission bits")

    def test_protected_roots_and_symlink_ancestors(self):
        pin = self.publish()["commit"]
        for directory in (self.private, self.root / "store", self.repo.cache.root):
            with self.assertRaisesRegex(folder.FolderError, "private"):
                self.call("plan", source=str(directory))
            target = directory / "new"
            with self.assertRaisesRegex(folder.FolderError, "private"):
                self.call("restore", revision=pin, destination=str(target))
            self.assertFalse(target.exists())
        alias = self.root / "shortcut"
        alias.symlink_to(self.source)
        with self.assertRaises(folder.FolderError):
            self.call("restore", revision=pin, destination=str(alias / "new"))
        self.assertFalse((self.source / "new").exists())

    def test_restore_racing_dangling_link_keeps_the_name(self):
        (self.source / "data").write_bytes(b"original")
        pin = self.publish()["commit"]

        def occupy(event):
            if not self.destination.is_symlink():
                self.destination.symlink_to("absent")

        with self.assertRaisesRegex(folder.FolderError, "new destination"):
            self.call("restore", revision=pin, progress=occupy)
        self.assertEqual(os.readlink(self.destination), "absent")
        self.assertFalse((self.root / "absent").exists())
        self.assertFalse(list(self.root.glob(".astra-folder-*")))

    def test_staged_file_with_second_name_never_receives_data(self):
        (self.source / "data").write_bytes(b"original")
        pin = self.publish()["commit"]
        second = self.private / "second"

        def alias(event):
            if not second.exists():
                staged, = self.root.glob(".astra-folder-*/payload/data")
                os.link(staged, second)

        with self.assertRaisesRegex(folder.FolderError, "changed"):
            self.call("restore", revision=pin, progress=alias)
        self.assertEqual(second.read_bytes(), b"")
        self.assertFalse(self.destination.exists())
        self.assertFalse(list(self.root.glob(".astra-folder-*")))

    @unittest.skipUnless(MAC, "macOS system temp aliases")
    def test_mac_temp_alias_keeps_private_roots_protected(self):
        for prefix in ("tmp", "var"):
            physical = Path(f"/private/{prefix}/sample")
            self.assertEqual(folder._absolute(f"/{prefix}/sample"), physical)
        if not str(self.root).startswith(("/private/tmp/", "/private/var/")):
            self.skipTest("use a macOS system temp directory")
        short = Path(str(self.root).removeprefix("/private"))
        self.assertTrue(short.samefile(self.root))
        self.source = short / self.source.name
        self.destination = short / self.destination.name
        (self.source / "ok").write_bytes(b"ok")
        pin = self.roundtrip()["commit"]
        with self.assertRaisesRegex(folder.FolderError, "private"):
            self.call("plan", source=str(short / "PRIVATE\u0301"))
        with self.assertRaisesRegex(folder.FolderError, "private"):
            self.call("restore", destination=str(short / self.private.name / "new"), revision=pin)

    @unittest.skipUnless(MAC, "Darwin metadata lookup")
    def test_metadata_failure_or_truncated_response_blocks_copy(self):
        (self.source / "data").write_bytes(b"keep")
        plan = self.call("plan")
        for status in (-1, 0):
            with self.subTest(status=status), patch.object(folder.ctypes, "CDLL") as library:
                library.return_value.getattrlistat.return_value = status
                self.assert_preflight_rejects(plan, "Cannot check Mac permissions")

    @unittest.skipUnless(MAC, "macOS resource forks")
    def test_fork_added_after_upload_cannot_publish(self):
        item = self.source / "data"
        item.write_bytes(b"reviewed")
        plan = self.call("plan")
        changed = []

        def attach(event):
            if event["phase"] == "upload" and event["files"] and not changed:
                subprocess.run(
                    ["/usr/bin/xattr", "-w", "com.apple.ResourceFork", "new", item], check=True
                )
                changed.append(True)

        with self.assertRaisesRegex(folder.FolderError, "source changed|resource fork"):
            self.call("import", base=self.base, manifest=plan["manifest"], progress=attach)
        self.assertTrue(changed)
        self.assertEqual(self.repo.head("main")[0], self.base)

    @unittest.skipUnless(MAC, "macOS resource forks")
    def test_fork_only_file_refused_after_an_empty_file_plan(self):
        item = self.source / "fork"
        item.touch()
        plain = self.call("plan")
        key = "com.apple.ResourceFork"
        subprocess.run(["/usr/bin/xattr", "-w", key, "synthetic", item], check=True)
        self.assert_preflight_rejects(plain, "resource fork")
        self.assertEqual(item.read_bytes(), b"")
        value = subprocess.check_output(["/usr/bin/xattr", "-p", key, item])
        self.assertEqual(value.strip(), b"synthetic")

    @unittest.skipUnless(MAC, "macOS access control lists")
    def test_deny_execute_acl_never_publishes_a_more_permissive_copy(self):
        item = self.source / "sample"
        item.write_bytes(b"synthetic")
        item.chmod(0o755)
        plan = self.call("plan")
        subprocess.run(["/bin/chmod", "+a", "everyone deny execute", item], check=True)
        self.assertFalse(os.access(item, os.X_OK))
        self.assert_preflight_rejects(plan, "ACL")
        self.assertFalse(os.access(item, os.X_OK))

    @unittest.skipUnless(MAC, "macOS access control lists")
    def test_acls_on_root_subdirectory_and_symlink(self):
        directory = self.source / "directory"
        directory.mkdir()
        link = self.source / "shortcut"
        link.symlink_to("directory")
        plan = self.call("plan")
        for item in (self.source, directory, link):
            with self.subTest(item=item.name):
                chmod = ["/bin/chmod"] + (["-h"] if item.is_symlink() else [])
                subprocess.run([*chmod, "+a", "everyone deny writeattr", item], check=True)
                try:
                    self.assert_preflight_rejects(plan, "ACL")
                finally:
                    subprocess.run([*chmod, "-N", item], check=True)

    @unittest.skipUnless(MAC, "macOS extended attributes and BSD flags")
    def test_ordinary_extended_attributes_do_not_block_copy(self):
        item = self.source / "tagged"
        item.write_bytes(b"ordinary")
        os.chflags(item, stat.UF_HIDDEN)
        attrs = {
            "org.astra.fixture": b"synthetic",
            "com.apple.quarantine": b"0081;00000000;Astra;",
            "com.apple.metadata:_kMDItemUserTags": plistlib.dumps(["test"], fmt=plistlib.FMT_BINARY),
        }
        for key, value in attrs.items():
            subprocess.run(["/usr/bin/xattr", "-wx", key, value.hex(), item], check=True)
        self.roundtrip()
        self.assertEqual((self.destination / "tagged").read_bytes(), b"ordinary")
        self.assertTrue(item.stat().st_flags & stat.UF_HIDDEN)
        present = subprocess.check_output(["/usr/bin/xattr", item]).splitlines()
        for key in attrs:
            self.assertIn(key.encode(), present)

    @unittest.skipUnless(MAC, "macOS resource forks")
    def test_verify_refuses_a_fork_added_after_import(self):
        item = self.source / "data"
        item.write_bytes(b"ordinary")
        pin = self.publish()["commit"]
        subprocess.run(
            ["/usr/bin/xattr", "-w", "com.apple.ResourceFork", "synthetic", item], check=True
        )
        with self.assertRaisesRegex(folder.FolderError, "resource fork"):
            self.call("verify", revision=pin)
        self.assertEqual(self.repo.head("main")[0], pin)


if __name__ == "__main__":
    unittest.main()
