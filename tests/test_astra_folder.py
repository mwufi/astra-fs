"""Offline directory import regressions. Synthetic files only, no cloud account required."""

from __future__ import annotations

import errno
import importlib.util
import json
import os
import random
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from reference.driftfs.layout import check_target, key
from reference.driftfs.mount import Overlay
from reference.driftfs.repo import Repo
from scripts import astra_folder as folder

PATH = "Projects/node_modules"
PACKAGE = "@scope/astra-example"
TOOL = ".bin/astra-example"
CLI = "#!/usr/bin/env node\nconsole.log(require('./index.js'))\n"
ERROR = folder.FolderError
STORE = ROOT / "scripts/astra_folder.py"


def package_fixture(package):
    package.mkdir(parents=True)
    manifest = {"name": PACKAGE, "version": "1.0.0", "bin": {"astra-example": "cli.js"}}
    (package / "package.json").write_text(json.dumps(manifest))
    (package / "cli.js").write_text(CLI)
    (package / "cli.js").chmod(0o755)
    (package / "index.js").write_text("module.exports = 'astra-ok'\n")


def node_fixture(source):
    package_fixture(source / PACKAGE)
    (source / ".bin").mkdir()
    (source / TOOL).symlink_to("../" + PACKAGE + "/cli.js")
    (source / ".package-lock.json").write_text("{}\n")


class FolderTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / "node_modules"
        self.destination = self.root / "restored"
        self.initial = self.root / "initial"
        self.initial.mkdir()
        (self.initial / "keep").write_bytes(b"before")
        self.repo = Repo(self.root / "store", self.root / "cache", workers=3)
        self.base = self.repo.push("main", self.initial).id
        node_fixture(self.source)
        self.plan = {"action": "plan", "branch": "main", "source": str(self.source), "path": PATH}

    def request(self):
        result = folder.run(self.repo, self.plan)
        return dict(self.plan, action="import", base=result["base"], manifest=result["manifest"])

    def publish(self):
        return folder.run(self.repo, self.request())["commit"]

    def restore(self, revision):
        return {
            "action": "restore",
            "revision": revision,
            "path": PATH,
            "destination": str(self.destination),
        }

    def verify(self, revision):
        return {"action": "verify", "revision": revision, "path": PATH, "source": str(self.source)}

    def test_copy_once_preserves_workspace_and_verifies_each_pack_once(self):
        (self.source / "empty").mkdir()
        (self.source / "zero").touch()
        (self.source / "same").write_bytes((self.source / PACKAGE / "index.js").read_bytes())
        before = self.repo.io.counts.copy()
        events = []
        plan = folder.run(self.repo, self.plan, events.append)
        self.assertEqual(plan["base"], self.base)
        self.assertEqual((plan["files"], plan["directories"], plan["links"]), (6, 5, 1))
        self.assertEqual(self.repo.io.counts["puts"], before["puts"])
        i = folder.run(self.repo, self.request(), events.append)
        self.assertEqual(i["manifest"], plan["manifest"])
        after = self.repo.io.counts - before
        self.assertEqual(after["refs_puts"], 1)
        self.assertEqual(after["commits_puts"], 1)
        self.assertEqual(after["packs_puts"], 1)
        commit = i["commit"]
        view = self.repo.snapshot()
        self.assertEqual(view.id, commit)
        self.assertEqual(view.commit["parents"], [self.base])
        self.assertEqual(view.read("keep"), b"before")
        self.assertEqual(view.entry(PATH + "/" + TOOL)["target"], "../" + PACKAGE + "/cli.js")
        self.assertNotIn("Projects", self.repo.snapshot(self.base).entries)
        self.assertTrue((self.source / TOOL).is_symlink())
        for action in (self.verify(commit), self.restore(commit)):
            before = self.repo.io.counts.copy()
            result = folder.run(self.repo, action, events.append)
            self.assertEqual(result["manifest"], plan["manifest"])
            self.assertEqual((self.repo.io.counts - before)["packs_gets"], 1)
        self.assertEqual({e["phase"] for e in events}, {"scan", "verify", "upload", "restore"})
        self.assertEqual(events[-1]["bytes"], plan["bytes"])
        self.assertEqual(events[-1]["files"], plan["files"])
        self.assertTrue((self.destination / "empty").is_dir())
        self.assertTrue((self.destination / TOOL).is_symlink())
        self.assertEqual((self.destination / TOOL).read_text(), CLI)
        self.assertEqual(stat.S_IMODE((self.destination / TOOL).stat().st_mode), 0o755)
        self.assertEqual((self.destination / ".package-lock.json").read_text(), "{}\n")
        self.assertEqual(self.destination.stat().st_mtime_ns, self.source.stat().st_mtime_ns)
        with self.assertRaisesRegex(ERROR, "new destination"):
            folder.run(self.repo, self.plan)
        with self.assertRaisesRegex(ERROR, "new destination"):
            folder.run(self.repo, self.restore(commit))

    @unittest.skipUnless(shutil.which("npm") and shutil.which("node"), "npm and node required")
    def test_real_offline_npm_install_uses_restored_executable_and_require(self):
        env = {
            "PATH": os.environ["PATH"],
            "HOME": str(self.root),
            "npm_config_userconfig": os.devnull,
            "npm_config_offline": "true",
            "npm_config_cache": str(self.root / "npm-cache"),
        }
        package = self.root / "package"
        package_fixture(package)
        project = self.root / "project"
        project.mkdir()
        (project / "package.json").write_text('{"name":"test","private":true}')
        subprocess.run(
            ["npm", "pack", "--ignore-scripts", "--silent"],
            cwd=package,
            env=env,
            capture_output=True,
            check=True,
            timeout=30,
        )
        tarball = next(package.glob("*.tgz"))
        subprocess.run(
            [
                "npm",
                "install",
                "--offline",
                "--ignore-scripts",
                "--no-audit",
                "--no-fund",
                str(tarball),
            ],
            cwd=project,
            env=env,
            capture_output=True,
            check=True,
            timeout=30,
        )
        self.source = project / "node_modules"
        self.plan["source"] = str(self.source)
        self.assertTrue((self.source / TOOL).is_symlink())
        revision = self.publish()
        folder.run(self.repo, self.verify(revision))
        out = self.root / "new-project"
        out.mkdir()
        self.destination = out / "node_modules"
        folder.run(self.repo, self.restore(revision))
        for command in (
            [self.destination / TOOL],
            ["node", "-p", "require('@scope/astra-example')"],
        ):
            value = subprocess.run(
                command, cwd=out, env=env, capture_output=True, check=True, timeout=10
            ).stdout
            self.assertEqual(value, b"astra-ok\n")

    def test_symlink_rules_rechecked_on_overlay_rename_and_exchange(self):
        self.assertEqual(check_target("../target", "dir/x"), "../target")
        self.assertEqual(check_target("../../target", "a/b/x"), "../../target")
        self.assertEqual(check_target("./..//../target", "a/b/x"), "./..//../target")
        for target in ("../target", "foo/../target", "/target", "a\0b"):
            with self.assertRaises(ValueError):
                check_target(target)
        overlay = Overlay(self.repo.snapshot(), self.root / "spool")
        overlay.mkdir("/a", 0o755)
        overlay.mkdir("/a/b", 0o755)
        overlay.symlink("/a/b/tool", "../../keep")
        for old, new, flags in (
            ("/a/b/tool", "/a/shortcut", 0),
            ("/a/b", "/b", 0),
            ("/keep", "/a/b/tool", 2),
        ):
            with self.subTest(old=old), self.assertRaises(OSError) as exc:
                overlay.rename(old, new, flags)
            self.assertEqual(exc.exception.errno, errno.EINVAL)
            self.assertEqual(overlay.readlink("/a/b/tool"), "../../keep")
        overlay.rename("/a/b", "/a/c")
        self.assertEqual(overlay.readlink("/a/c/tool"), "../../keep")

    def test_unsafe_links_special_files_and_private_roots_are_not_omitted(self):
        link = self.source / ".bin/bad"
        for target in ("../../private", "../@scope/../../private", "/absolute", "./../../private"):
            link.symlink_to(target)
            with self.assertRaisesRegex(ERROR, "escape"):
                folder.run(self.repo, self.plan)
            link.unlink()
        os.mkfifo(link)
        with self.assertRaisesRegex(ERROR, "unsupported"):
            folder.run(self.repo, self.plan)
        link.unlink()
        for private in (self.root, self.source / ".bin"):
            with self.assertRaisesRegex(ERROR, "private"):
                folder.run(self.repo, self.plan, private_roots=[private])
        with self.assertRaisesRegex(ERROR, "private"):
            folder.run(self.repo, dict(self.plan, source=str(self.root / "store")))

    def test_subtree_restore_rejects_an_otherwise_safe_link_outside_projection(self):
        (self.initial / "tree").mkdir()
        (self.initial / "tree/link").symlink_to("../keep")
        commit = self.repo.push("main", self.initial, self.base)
        self.assertEqual(commit.entry("tree/link")["target"], "../keep")
        with self.assertRaisesRegex(ERROR, "escape"):
            folder.run(self.repo, dict(self.restore(commit.id), path="tree"))
        self.assertFalse(self.destination.exists())

    def test_source_and_destination_ancestors_must_not_be_symlinks(self):
        alias = self.root / "alias"
        alias.symlink_to(self.root, target_is_directory=True)
        for path in (alias / self.source.name, alias, self.source / "../node_modules"):
            with self.assertRaises(ERROR):
                folder.run(self.repo, dict(self.plan, source=str(path)))
        commit = self.publish()
        with self.assertRaises(ERROR):
            folder.run(self.repo, dict(self.restore(commit), destination=str(alias / "x")))
        self.assertFalse((self.root / "x").exists())

    def test_destination_conflicts_case_aliases_and_branch_race(self):
        aliases = {"Docs": {"kind": "dir"}, "DOCS": {"kind": "dir"}}
        with self.assertRaisesRegex(ERROR, "new destination"):
            folder._reserve(aliases, "Docs/tools")
        for value in ("keep", "keep/child", "KEEP/n", ".astra.json/clone", "../a", "/a", "p//n"):
            with self.subTest(value=value), self.assertRaises(ERROR):
                folder.run(self.repo, dict(self.plan, path=value))
        action = self.request()
        (self.initial / "other").touch()
        winner = self.repo.push("main", self.initial, self.base)
        before = self.repo.io.counts["puts"]
        with self.assertRaisesRegex(ERROR, "branch changed"):
            folder.run(self.repo, action)
        self.assertEqual(self.repo.io.counts["puts"], before)
        self.assertEqual(self.repo.head("main")[0], winner.id)
        # A second writer can also advance the branch while this import uploads.
        action = self.request()
        latest = []

        def publish_competitor(report):
            if report["phase"] == "upload" and report["files"] and not latest:
                (self.initial / "winner").touch()
                latest.append(self.repo.push("main", self.initial, winner.id))

        with self.assertRaisesRegex(ERROR, "branch changed"):
            folder.run(self.repo, action, publish_competitor)
        self.assertEqual(self.repo.head("main")[0], latest[0].id)
        self.assertNotIn(PATH, self.repo.snapshot().entries)

    def test_review_covers_bytes_modes_links_and_destination(self):
        action = self.request()
        for rel, replacement in (("x", b"new"), (".package-lock.json", b"[]\n")):
            target = self.source / rel
            before = target.read_bytes() if target.exists() else None
            target.write_bytes(replacement)
            with self.assertRaisesRegex(ERROR, "source changed"):
                folder.run(self.repo, action)
            target.unlink() if before is None else target.write_bytes(before)
        cli = self.source / PACKAGE / "cli.js"
        cli.chmod(0o644)
        with self.assertRaisesRegex(ERROR, "source changed"):
            folder.run(self.repo, action)
        cli.chmod(0o755)
        with self.assertRaisesRegex(ERROR, "source changed"):
            folder.run(self.repo, dict(action, path="other"))
        link = self.source / TOOL
        link.unlink()
        link.symlink_to("../" + PACKAGE + "/index.js")
        with self.assertRaisesRegex(ERROR, "source changed"):
            folder.run(self.repo, action)
        self.assertEqual(self.repo.head("main")[0], self.base)

    def test_unreviewed_symlink_swap_never_uploads_or_publishes(self):
        action = self.request()
        before = self.repo.io.counts.copy()

        def swap(report):
            if report["phase"] == "upload" and not report["files"]:
                (self.source / "@scope").rename(self.root / "old")
                (self.source / "@scope").symlink_to(self.root / "old", target_is_directory=True)

        with self.assertRaises(ERROR):
            folder.run(self.repo, action, swap)
        self.assertEqual((self.repo.io.counts - before)["puts"], 0)
        self.assertEqual(self.repo.head("main")[0], self.base)

    def test_modified_source_during_upload_is_detected_before_publication(self):
        def modify(report):
            if report["phase"] == "upload" and report["files"]:
                (self.source / ".package-lock.json").write_bytes(b"other")

        with self.assertRaisesRegex(ERROR, "source changed"):
            folder.run(self.repo, self.request(), modify)
        self.assertEqual(self.repo.head("main")[0], self.base)

    def test_corrupted_origin_is_detected_even_with_a_warm_cache(self):
        revision = self.publish()
        snapshot = self.repo.snapshot(revision)
        name = PATH + "/" + PACKAGE + "/cli.js"
        self.assertEqual(snapshot.read(name), CLI.encode())
        pack = snapshot.entry(name)["chunks"][0][2]
        self.repo.blob("packs", pack)
        location = self.repo.io.store.root / key("packs", pack)
        data = location.read_bytes()
        location.write_bytes(bytes([data[0] ^ 1]) + data[1:])
        for request in (self.verify(revision), self.restore(revision)):
            with self.assertRaisesRegex(ERROR, "Integrity"):
                folder.run(self.repo, request)
        self.assertFalse(self.destination.exists())
        self.assertFalse(list(self.root.glob(".astra-folder-*")))

    def test_cancel_just_before_publication_skips_both_visibility_boundaries(self):
        def interrupt(request, phase):
            stopped = []

            def on_progress(event):
                if event["phase"] == phase and event["files"] == 4:
                    stopped.append(True)

            with self.assertRaisesRegex(ERROR, "cancelled"):
                folder.run(self.repo, request, on_progress, cancelled=lambda: bool(stopped))

        action = self.request()
        interrupt(action, "upload")
        self.assertEqual(self.repo.head("main")[0], self.base)
        revision = self.publish()
        interrupt(self.restore(revision), "restore")
        self.assertFalse(self.destination.exists())
        self.assertFalse(list(self.root.glob(".astra-folder-*")))

    def test_restore_never_replaces_a_directory_created_concurrently(self):
        revision = self.publish()

        def race(report):
            if not self.destination.exists():
                self.destination.mkdir()
                (self.destination / "mine").write_text("preserve")

        with self.assertRaisesRegex(ERROR, "new destination"):
            folder.run(self.repo, self.restore(revision), race)
        self.assertEqual((self.destination / "mine").read_text(), "preserve")
        self.assertFalse(list(self.root.glob(".astra-folder-*")))

    def test_failed_put_keeps_branch_intact_and_redacts_provider_errors(self):
        action = self.request()
        private = "secret key never printed " + str(self.root)
        with (
            patch.object(self.repo.io.store, "put", side_effect=RuntimeError(private)),
            self.assertRaises(ERROR) as caught,
        ):
            folder.run(self.repo, action)
        self.assertNotIn(str(self.root), str(caught.exception))
        self.assertNotIn("secret", str(caught.exception))
        self.assertEqual(self.repo.head("main")[0], self.base)

    def test_randomized_tree_and_injected_restore_failures(self):
        rand = random.Random(4211)
        for i in range(100):
            path = self.source / f"pkg-{rand.randrange(10)}" / f"{i}-文.js"
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(rand.randbytes(rand.randrange(16384)))
            path.chmod(rand.choice((0o644, 0o444, 0o751)))
        (self.source / "large.bin").write_bytes(rand.randbytes(400_000))
        plan = self.request()
        revision = folder.run(self.repo, plan)["commit"]
        original = os.pwrite
        for fail_at in rand.sample(range(80), 4):
            calls = []

            def fail(fd, data, offset, calls=calls, fail_at=fail_at):
                if len(calls) == fail_at:
                    raise OSError(errno.ENOSPC, "full")
                calls.append(offset)
                return original(fd, data, offset)

            with patch.object(os, "pwrite", side_effect=fail), self.assertRaises(ERROR):
                folder.run(self.repo, self.restore(revision))
            self.assertFalse(self.destination.exists())
            self.assertFalse(list(self.root.glob(".astra-folder-*")))
        restored = folder.run(self.repo, self.restore(revision))
        verify = folder.run(self.repo, dict(self.verify(revision), source=str(self.destination)))
        self.assertEqual(restored["manifest"], verify["manifest"])
        self.assertEqual(verify["manifest"], plan["manifest"])

    @unittest.skipUnless(os.environ.get("DRIFT_BIN"), "set DRIFT_BIN to test native Blood checkout")
    def test_native_blood_checkout_of_folder_commit(self):
        revision = self.publish()
        env = {"PATH": os.defpath, "DRIFT_STORE": str(self.repo.io.store.root)}
        binary = Path(os.environ["DRIFT_BIN"]).resolve(strict=True)
        for args in (["verify", revision, "--history"], ["checkout", revision, self.destination]):
            subprocess.run([binary, *args], capture_output=True, check=True, timeout=60, env=env)
        link = self.destination / PATH / TOOL
        self.assertTrue(link.is_symlink())
        self.assertEqual(os.readlink(link), "../" + PACKAGE + "/cli.js")
        self.assertEqual(link.read_text(), CLI)
        self.assertEqual(stat.S_IMODE(link.stat().st_mode), 0o755)

    def test_local_json_helper_protocol(self):
        for request, code in ((self.plan, 0), (dict(self.plan, source="/"), 1)):
            p = subprocess.run(
                [sys.executable, "-IB", STORE, "--store", self.root / "store", "--json"],
                input=json.dumps(request) + "\n",
                text=True,
                cwd=self.root,
                capture_output=True,
                timeout=20,
                check=False,
            )
            self.assertEqual(p.returncode, code, p.stderr)
            self.assertEqual(p.stderr, "")
            self.assertNotIn(str(self.root), p.stdout)
            events = [json.loads(line) for line in p.stdout.splitlines()]
            if code:
                self.assertIn("error", events[-1])
            else:
                self.assertIn("progress", events[0])
                self.assertEqual(events[-1]["result"]["base"], self.base)

    @unittest.skipUnless(
        importlib.util.find_spec("moto") and importlib.util.find_spec("boto3"),
        "optional Moto S3 emulator and boto3 required",
    )
    def test_loopback_s3_offline_roundtrip(self):
        import gateway_s3

        with patch.dict(os.environ, clear=True):
            os.environ.update(
                HOME=str(self.root),
                TMPDIR=str(self.root),
                NO_PROXY="127.0.0.1",
                AWS_ACCESS_KEY_ID="testing",
                AWS_SECRET_ACCESS_KEY="testing",
                AWS_EC2_METADATA_DISABLED="true",
                AWS_DEFAULT_REGION="us-east-1",
                AWS_CONFIG_FILE=os.devnull,
                AWS_SHARED_CREDENTIALS_FILE=os.devnull,
            )
            with gateway_s3.emulator() as (meter, _, _versions):
                self.repo = Repo(gateway_s3.STORE)
                self.repo.push("main", self.initial)
                meter.take()
                revision = self.publish()
                updates = [event for event in meter.take() if event.method == "PUT"]
                self.assertEqual(sum(e.key == "refs/main" for e in updates), 1)
                self.assertEqual(sum(e.key.startswith("packs/") for e in updates), 1)
                self.assertTrue(next(e.match for e in updates if e.key == "refs/main"))
                folder.run(self.repo, self.verify(revision))
                folder.run(self.repo, self.restore(revision))
                self.assertEqual((self.destination / TOOL).read_text(), CLI)


if __name__ == "__main__":
    unittest.main()
