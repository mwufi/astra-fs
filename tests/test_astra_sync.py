"""Two POSIX work folders, two CLI processes and an isolated reference or Blood gateway."""

import contextlib
import hashlib
import io
import json
import os
import plistlib
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts import astra, astra_auth, astra_gateway, astra_sync
from reference.driftfs.store import LocalStore


class SyncTest(unittest.TestCase):
    def setUp(self, *, batch_small=False):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.a = self.root / "agent A"
        self.b = self.root / "agent B"
        auth = str(self.root / "clients.json")
        tokens = self.root / "tokens"
        with contextlib.redirect_stdout(io.StringIO()):
            for cmd in [
                ["init"], ["add", "--name", "worker", "--branch", "shots", "--subtree", "work"]
            ]:
                self.assertEqual(
                    astra_auth.main([*cmd, "--auth-file", auth, "--output-dir", str(tokens)]), 0
                )
        backend = ["--bin", os.environ["DRIFT_BIN"]] if os.getenv("DRIFT_BIN") else ["--reference"]
        if batch_small:
            backend.append("--batch-small")
        opts = astra_gateway.options(
            backend
            + [
                "--store", str(self.root / "objects"), "--auth-file", auth, "--state",
                str(self.root / "stage"), "--init", "--port", "0",
            ]
        )
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        server = stack.enter_context(astra_gateway.serve(opts))
        thread = threading.Thread(target=server.serve_forever, args=(0.02,))
        thread.start()
        stack.callback(thread.join, 5)
        stack.callback(server.shutdown)
        self.env = {
            "PATH": os.environ["PATH"], "HOME": str(self.root), "TMPDIR": str(self.root),
            "ASTRA_URL": f"http://127.0.0.1:{server.server_port}",
            "ASTRA_TOKEN_FILE": str(tokens / "worker.token"),
            "ASTRA_BRANCH": "shots", "ASTRA_SYNC_STATE_DIR": str(self.root / "private"),
        }
        self.api = astra.Gateway(self.env["ASTRA_URL"], str(tokens / "agent.token"))
        self.addCleanup(self.api.close)
        self.main = self.api.head("main")
        self.api.json("fork", {"branch": "shots", "base": self.main})
        self.options = ["--subtree", "work", "--once"]

    def invoke(self, folder, *args, status=0, env=None, target=None):
        command = target or [ROOT / "scripts/astra_sync.py"]
        result = subprocess.run(
            [sys.executable, "-I", "-B", *command, folder, *self.options, *args],
            env=self.env | (env or {}), cwd=self.root, capture_output=True, timeout=60, check=False,
        )
        self.assertEqual(result.returncode, status, (result.stderr, result.stdout))
        self.assertNotIn(b"Traceback", result.stderr)
        self.assertNotIn(Path(self.env["ASTRA_TOKEN_FILE"]).read_bytes().strip(), result.stderr)
        if status:
            return result.stderr
        return json.loads(result.stdout)

    def seed(self, data=b"base"):
        self.invoke(self.a)
        (self.a / "note.txt").write_bytes(data)
        self.invoke(self.a)
        self.invoke(self.b)

    def meter(self):
        return self.api.json("meter")

    def paths(self):
        return {e["path"] for e in self.api.tree("shots")["entries"]}

    def test_bidirectional_files_folders_renames_and_deletes(self):
        self.invoke(self.a)
        d = self.a / "old"
        (d / "empty").mkdir(parents=True)
        (d / "notes + 1.txt").write_bytes(b"first")
        (d / "zero").touch()
        self.assertEqual(self.invoke(self.a)["uploaded"], 2)
        self.assertEqual(self.invoke(self.b)["downloaded"], 2)
        self.assertTrue((self.b / "old/empty").is_dir())
        (self.b / "old/notes + 1.txt").write_bytes(b"second")
        self.invoke(self.b)
        self.invoke(self.a)
        self.assertEqual((d / "notes + 1.txt").read_bytes(), b"second")
        before = self.meter()
        d.rename(self.a / "new")
        self.assertEqual(self.invoke(self.a)["renamed"], 2)
        self.assertEqual(self.invoke(self.b)["renamed"], 2)
        self.assertEqual(self.meter(), before)
        self.assertFalse((self.b / "old").exists())
        self.assertEqual((self.b / "new/notes + 1.txt").read_bytes(), b"second")
        self.assertTrue((self.b / "new/empty").is_dir())
        shutil.rmtree(self.b / "new")
        self.invoke(self.b)
        self.invoke(self.a)
        self.assertEqual(list(self.a.iterdir()), [])
        self.assertEqual(self.paths(), {"work"})
        self.assertEqual(self.api.head("main"), self.main)

    def test_restored_older_branch_keeps_newer_unchanged_local_bytes(self):
        self.seed()
        old = self.api.head("shots")
        (self.a / "note.txt").write_bytes(b"newer version")
        (self.a / "new-file.txt").write_bytes(b"must remain")
        new = self.invoke(self.a)["commit"]
        self.assertNotEqual(new, old)
        self.invoke(self.b)
        self.assertEqual((self.b / "note.txt").read_bytes(), b"newer version")
        store = LocalStore(self.root / "objects")
        with self.session(self.b) as (sync, api):
            self.assertEqual(sync.once(api)["commit"], new)
            _, tag = store.read_ref("refs/shots")
            store.cas("refs/shots", tag, old.encode("ascii"))
            with self.assertRaisesRegex(astra_sync.HistoryChanged, "branch history"):
                sync.once(api)
        message = self.invoke(self.b, status=1)
        self.assertIn(b"branch history", message)
        self.assertEqual((self.b / "note.txt").read_bytes(), b"newer version")
        self.assertEqual((self.b / "new-file.txt").read_bytes(), b"must remain")
        self.assertEqual(self.api.head("shots"), old)

    def test_restored_branch_after_acknowledged_upload_keeps_newer_baseline(self):
        self.seed()
        old = self.api.head("shots")
        (self.a / "note.txt").write_bytes(b"acked upload")
        code = """
import os, sys
sys.path.insert(0, sys.argv.pop(1))
from scripts import astra_sync
publish = astra_sync.Sync.publish
def crash(self, *args):
    publish(self, *args)
    os._exit(67)
astra_sync.Sync.publish = crash
sys.exit(astra_sync.main())
"""
        self.invoke(self.a, status=67, target=["-c", code, ROOT])
        newer = self.api.head("shots")
        self.assertNotEqual(newer, old)
        with self.session(self.a) as (sync, _):
            self.assertEqual(sync.ledger.get("trusted_head"), newer)
            self.assertEqual(sync.ledger.get("Fnote.txt")["sha"],
                             hashlib.sha256(b"acked upload").hexdigest())
            self.assertIsNone(sync.ledger.get("Unote.txt"))
        store = LocalStore(self.root / "objects")
        _, tag = store.read_ref("refs/shots")
        store.cas("refs/shots", tag, old.encode("ascii"))
        self.assertIn(b"branch history", self.invoke(self.a, status=1))
        self.assertEqual((self.a / "note.txt").read_bytes(), b"acked upload")

    def test_restored_branch_with_lost_upload_ack_keeps_pending_witness(self):
        self.seed()
        old = self.api.head("shots")
        (self.a / "note.txt").write_bytes(b"published without acknowledgement")
        transfer = astra.transfer

        def lose_ack(*args):
            transfer(*args)
            raise SystemExit(67)

        with (
            self.session(self.a) as (sync, api),
            patch.object(astra, "transfer", side_effect=lose_ack),
            self.assertRaises(SystemExit),
        ):
            sync.once(api)
        self.assertNotEqual(self.api.head("shots"), old)
        store = LocalStore(self.root / "objects")
        _, tag = store.read_ref("refs/shots")
        store.cas("refs/shots", tag, old.encode("ascii"))
        with self.session(self.a) as (sync, api):
            self.assertIsNotNone(sync.ledger.get("Unote.txt"))
            with self.assertRaisesRegex(astra_sync.HistoryChanged, "branch history"):
                sync.once(api)
            self.assertIsNotNone(sync.ledger.get("Unote.txt"))
        self.assertEqual((self.a / "note.txt").read_bytes(), b"published without acknowledgement")

    def test_restored_branch_stops_after_safe_local_recovery(self):
        self.seed()
        old = self.api.head("shots")
        (self.b / "note.txt").write_bytes(b"remote newer")
        self.invoke(self.b)
        self.interrupt_operation("rename", "old")
        stage, = self.a.glob(".astra-sync-*")
        self.assertEqual((stage / "old").read_bytes(), b"base")
        store = LocalStore(self.root / "objects")
        _, tag = store.read_ref("refs/shots")
        store.cas("refs/shots", tag, old.encode("ascii"))
        with self.session(self.a) as (session, api):
            def pause():
                raise RuntimeError("paused")

            worker = astra_sync.Sync(session.args, session.folder, checkpoint=pause)
            with self.assertRaisesRegex(RuntimeError, "paused"):
                worker.once(api)
        self.assertEqual((self.a / "note.txt").read_bytes(), b"base")
        self.assertFalse(stage.exists())
        self.assertIn(b"branch history", self.invoke(self.a, status=1))
        self.assertEqual((self.a / "note.txt").read_bytes(), b"base")

    def test_forward_head_after_staged_install_preserves_new_local_edit(self):
        self.seed()
        (self.b / "note.txt").write_bytes(b"remote first")
        self.invoke(self.b)
        self.interrupt_operation("rename", "old")
        (self.a / "note.txt").write_bytes(b"late local edit")
        (self.b / "note.txt").write_bytes(b"remote second")
        head = self.invoke(self.b)["commit"]
        result = self.invoke(self.a)
        self.assertNotEqual(result["commit"], head)
        self.assertEqual((self.a / "note.txt").read_bytes(), b"remote second")
        self.assertEqual((self.a / result["conflicts"][0]).read_bytes(), b"late local edit")

    def test_legacy_tracked_ledger_requires_review_before_sync(self):
        self.seed()
        with self.session(self.a) as (sync, _):
            with sync.ledger.db:
                sync.ledger.put("trusted_head", None)
        self.assertIn(b"branch history", self.invoke(self.a, status=1))
        self.assertEqual((self.a / "note.txt").read_bytes(), b"base")

    def test_identical_remote_bytes_do_not_hide_branch_rewind(self):
        self.seed()
        old = self.api.head("shots")
        created = self.api.json("apply", {
            "branch": "shots", "base": old, "message": "temporary folder",
            "ops": [{"op": "mkdir", "path": "work/temporary"}],
        })["commit"]
        new = self.api.json("apply", {
            "branch": "shots", "base": created, "message": "remove temporary folder",
            "ops": [{"op": "delete", "path": "work/temporary"}],
        })["commit"]
        self.assertEqual(self.invoke(self.b)["commit"], new)
        self.assertEqual((self.b / "note.txt").read_bytes(), b"base")
        store = LocalStore(self.root / "objects")
        _, tag = store.read_ref("refs/shots")
        store.cas("refs/shots", tag, old.encode("ascii"))
        self.assertIn(b"branch history", self.invoke(self.b, status=1))
        self.assertEqual((self.b / "note.txt").read_bytes(), b"base")

    def test_history_proof_pages_forward_commits_and_ignores_merge_side_parent(self):
        chain = [f"{number:064x}" for number in range(1, 131)]
        side = "f" * 64
        rows = {pin: {"id": pin, "parents": [chain[index - 1]] if index else []}
                for index, pin in enumerate(chain)}
        rows[chain[100]]["parents"].append(side)

        class HistoryAPI:
            def json(self, route):
                query = dict(pair.split("=", 1) for pair in route.partition("?")[2].split("&"))
                tip, limit, page = query["ref"], int(query["limit"]), []
                for _ in range(limit):
                    row = rows[tip]
                    page.append(row)
                    if not row["parents"]:
                        break
                    tip = row["parents"][0]
                return {"commits": page}

        sync = object.__new__(astra_sync.Sync)
        sync.api = HistoryAPI()
        sync.prove_ancestor(chain[0], chain[-1])
        with self.assertRaisesRegex(astra_sync.HistoryChanged, "branch history"):
            sync.prove_ancestor(side, chain[-1])
        with patch.object(astra_sync, "HISTORY_LIMIT", 2), self.assertRaisesRegex(
            astra_sync.HistoryChanged, "within 4096"
        ):
            sync.prove_ancestor(chain[0], chain[-1])

    def test_failed_final_upload_attempt_keeps_pending_source_for_review(self):
        self.seed()
        old = self.api.head("shots")
        (self.a / "note.txt").write_bytes(b"final commit rejected")
        with self.session(self.a) as (sync, api):
            original = api.json

            def reject_final(target, *args, **kwargs):
                if target.startswith("uploads/") and target.endswith("/commit"):
                    raise astra.Conflict("synthetic failed final commit")
                return original(target, *args, **kwargs)

            with patch.object(api, "json", side_effect=reject_final):
                with self.assertRaisesRegex(astra_sync.HistoryChanged, "continuity"):
                    sync.once(api)
            self.assertTrue(sync.ledger.get("Unote.txt")["commit_attempted"])
        self.assertEqual(self.api.head("shots"), old)
        self.assertEqual((self.a / "note.txt").read_bytes(), b"final commit rejected")

    def test_divergent_writes_keep_both_and_identical_edits_converge(self):
        self.seed()
        (self.a / "note.txt").write_bytes(b"left")
        (self.b / "note.txt").write_bytes(b"right")
        self.invoke(self.b)
        reply = self.invoke(self.a)
        self.assertEqual(len(reply["conflicts"]), 1)
        copy = reply["conflicts"][0]
        self.assertTrue(copy.endswith(".txt"))
        self.invoke(self.b)
        for folder in (self.a, self.b):
            self.assertEqual((folder / "note.txt").read_bytes(), b"right")
            self.assertEqual((folder / copy).read_bytes(), b"left")
            (folder / "note.txt").write_bytes(b"same")
        tip = self.invoke(self.a)["commit"]
        self.assertEqual(self.invoke(self.b)["conflicts"], [])
        self.assertEqual(self.invoke(self.a)["commit"], tip)
        self.assertEqual(self.paths(), {"work", "work/note.txt", "work/" + copy})

    def test_edit_wins_over_delete_on_either_side(self):
        self.seed()
        for changed, deleted, value in [(self.a, self.b, b"new one"), (self.b, self.a, b"new two")]:
            (changed / "note.txt").write_bytes(value)
            (deleted / "note.txt").unlink()
            self.invoke(self.a)
            self.invoke(self.b)
            self.invoke(self.a)
            for work in (self.a, self.b):
                self.assertEqual((work / "note.txt").read_bytes(), value)

    def test_large_file_deferral_never_installs_a_placeholder_or_deletes_unseen_data(self):
        self.invoke(self.a)
        data = b"v" * (astra.BLOCK + 19)
        (self.a / "movie.mp4").write_bytes(data)
        tip = self.invoke(self.a)["commit"]
        before = self.meter()
        limited = ["--max-file-bytes", "4096"]
        first = self.invoke(self.b, *limited)
        self.assertEqual(first["skipped"], ["movie.mp4"])
        self.assertEqual(first["deferred_conflicts"], [])
        self.assertFalse((self.b / "movie.mp4").exists())
        (self.b / "movie.mp4").write_bytes(b"local")
        pending = self.invoke(self.b, *limited)
        self.assertEqual(pending["commit"], tip)
        self.assertEqual(pending["deferred_conflicts"], ["movie.mp4"])
        self.assertEqual(pending["conflicts"], [])
        self.assertEqual((self.b / "movie.mp4").read_bytes(), b"local")
        self.assertEqual(self.meter(), before)
        reply = self.invoke(self.b)
        self.assertEqual(reply["deferred_conflicts"], [])
        self.assertEqual((self.b / "movie.mp4").read_bytes(), data)
        self.assertEqual((self.b / reply["conflicts"][0]).read_bytes(), b"local")
        self.assertEqual(self.meter()["ranges"] - before["ranges"], 2)

    def test_deferred_peer_update_reports_only_pending_local_edits(self):
        self.seed()
        (self.a / "note.txt").write_bytes(b"peer update")
        self.invoke(self.a)
        before = self.meter()
        limited = ["--max-file-bytes", "4"]
        self.assertEqual(self.invoke(self.b, *limited)["deferred_conflicts"], [])
        self.assertEqual((self.b / "note.txt").read_bytes(), b"base")
        (self.b / "note.txt").write_bytes(b"my edit")
        for _ in range(2):
            result = self.invoke(self.b, *limited)
            self.assertEqual(result["deferred_conflicts"], ["note.txt"])
            self.assertEqual(result["skipped"], ["note.txt"])
            self.assertFalse(result["conflicts"])
        self.assertEqual(self.meter(), before)
        self.assertEqual((self.b / "note.txt").read_bytes(), b"my edit")

    def test_over_limit_move_requires_verified_local_bytes_and_never_fetches(self):
        self.seed()
        (self.a / "note.txt").rename(self.a / "moved.txt")
        (self.a / "other.txt").write_bytes(b"also over the limit")
        self.invoke(self.a)
        before = self.meter()
        copy = shutil.copyfileobj

        def corrupt(src, dst, length):
            if isinstance(dst, astra_sync.Digest) and dst.output:
                dst.write(b"oops")  # Same length and unchanged source stamp.
            else:
                copy(src, dst, length)

        with self.session(self.b) as (sync, api):
            sync.args.max_file_bytes = 1
            with patch.object(shutil, "copyfileobj", corrupt), self.assertRaisesRegex(
                astra.Error, "changed move"
            ):
                sync.once(api)
            self.assertEqual((self.b / "note.txt").read_bytes(), b"base")
            self.assertFalse((self.b / "moved.txt").exists())
            result = sync.once(api)
        self.assertEqual(result["skipped"], ["other.txt"])
        self.assertEqual((result["renamed"], result["downloaded"]), (1, 0))
        self.assertEqual((self.b / "moved.txt").read_bytes(), b"base")
        self.assertFalse((self.b / "note.txt").exists())
        self.assertFalse((self.b / "other.txt").exists())
        self.assertEqual(self.meter(), before)

    @contextlib.contextmanager
    def session(self, folder):
        with patch.dict(os.environ, self.env), contextlib.ExitStack() as stack:
            args = astra_sync.arguments([str(folder), *self.options])
            work = stack.enter_context(astra_sync.workspace(args, self.api.origin))
            api = astra.Gateway(self.api.origin, self.env["ASTRA_TOKEN_FILE"])
            stack.callback(api.close)
            yield astra_sync.Sync(args, work), api

    def test_initial_import_guards_private_names_and_binds_folder_and_origin(self):
        self.a.mkdir()
        for name in ("note.txt", ".env", ".DS_Store", "worker.token", "id_rsa", "credentials.json"):
            (self.a / name).write_bytes(b"one")
        (self.a / ".git").mkdir()
        (self.a / ".git/config").write_bytes(b"repository credentials")
        self.assertIn(b"--import-existing", self.invoke(self.a, status=1))
        self.assertEqual(self.paths(), set())
        self.invoke(self.a, "--import-existing")
        self.assertEqual(self.paths(), {"work", "work/note.txt"})
        self.assertEqual(self.meter()["upload_bytes"], 3)
        self.assertEqual(len(list(self.a.iterdir())), 7)
        moved = self.invoke(self.a, env={"ASTRA_URL": "http://127.0.0.1:1"}, status=1)
        self.assertIn(b"gateway", moved)
        self.invoke(self.a, "--branch", "main", status=1)
        self.invoke(self.a, "--subtree", "work/inner", status=1)
        self.a.rename(self.root / "moved")
        self.invoke(self.a, status=1)
        self.assertFalse(self.a.exists())
        self.a.mkdir()
        self.invoke(self.a, status=1)
        self.assertEqual(self.paths(), {"work", "work/note.txt"})

    def test_node_modules_hidden_local_entries_block_partial_publication(self):
        self.invoke(self.a)
        head = self.api.head("shots")
        paths = self.paths()
        package = self.a / "project/node_modules"
        (package / ".pnpm/pkg/node_modules/pkg").mkdir(parents=True)
        (package / ".pnpm/pkg/node_modules/pkg/index.js").write_text("module.exports = 1\n")
        (package / "visible.js").write_text("visible\n")
        self.assertIn(b"incomplete node_modules", self.invoke(self.a, status=1))
        self.assertEqual(self.api.head("shots"), head)
        self.assertEqual(self.paths(), paths)
        self.assertEqual((package / "visible.js").read_text(), "visible\n")
        shutil.rmtree(package / ".pnpm")
        self.assertEqual(self.invoke(self.a)["uploaded"], 1)
        self.assertIn("work/project/node_modules/visible.js", self.paths())

    def test_node_modules_hidden_remote_entries_block_partial_hydration(self):
        self.seed()
        head = self.api.head("shots")
        published = self.api.json("apply", {
            "branch": "shots", "base": head, "message": "dependency tree",
            "ops": [
                {"op": "mkdir", "path": "work/node_modules"},
                {"op": "mkdir", "path": "work/node_modules/.pnpm"},
            ],
        })["commit"]
        self.assertIn(b"incomplete node_modules", self.invoke(self.b, status=1))
        self.assertEqual(self.api.head("shots"), published)
        self.assertEqual((self.b / "note.txt").read_bytes(), b"base")
        self.assertFalse((self.b / "node_modules").exists())
        self.api.json("apply", {
            "branch": "shots", "base": published, "message": "remove unsupported package metadata",
            "ops": [{"op": "delete", "path": "work/node_modules/.pnpm"}],
        })
        self.assertEqual(self.invoke(self.b)["created_local_dirs"], 1)
        self.assertTrue((self.b / "node_modules").is_dir())

    def test_selected_dependency_root_blocks_hidden_entries(self):
        self.options = ["--subtree", "work/node_modules", "--once"]
        self.invoke(self.a)
        head = self.api.head("shots")
        (self.a / ".bin").mkdir()
        (self.a / ".bin/cli").write_text("package executable\n")
        self.assertIn(b"incomplete node_modules", self.invoke(self.a, status=1))
        self.assertEqual(self.api.head("shots"), head)
        self.assertEqual((self.a / ".bin/cli").read_text(), "package executable\n")

    def test_physical_dependency_root_blocks_hidden_entries(self):
        selected = self.root / "node_modules"
        self.invoke(selected)
        head = self.api.head("shots")
        (selected / ".pnpm").mkdir()
        self.assertIn(b"incomplete node_modules", self.invoke(selected, status=1))
        self.assertEqual(self.api.head("shots"), head)
        self.assertTrue((selected / ".pnpm").is_dir())

    def test_deny_credential_aliases_and_symlink_traversal(self):
        self.invoke(self.a)
        token = Path(self.env["ASTRA_TOKEN_FILE"])
        target = self.a / "harmless.bin"
        for make in (
            lambda: target.symlink_to(token), lambda: os.link(token, target),
            lambda: target.write_bytes(token.read_bytes()),
            lambda: target.write_bytes(b"-----BEGIN PRIVATE KEY-----\n"),
            lambda: os.mkfifo(target),
        ):
            make()
            self.invoke(self.a, status=1)
            target.unlink()
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "keep").write_text("untouched")
        (self.a / "folder").symlink_to(outside, target_is_directory=True)
        self.invoke(self.a, status=1)
        self.invoke(self.a / "folder/new", status=1)
        self.assertFalse((outside / "new").exists())
        self.invoke(self.b, "--state-dir", self.b / "wrong", status=1)
        self.assertEqual(self.paths(), set())
        self.assertEqual(self.meter()["upload_bytes"], 0)
        self.assertEqual((outside / "keep").read_text(), "untouched")

    def test_scoped_access_and_single_writer_lock(self):
        self.invoke(self.a, "--subtree", "wrong", status=1)
        viewer = str(self.root / "tokens/viewer.token")
        self.invoke(self.a, env={"ASTRA_TOKEN_FILE": viewer}, status=1)
        with self.session(self.a):
            self.assertIn(b"already running", self.invoke(self.a, status=1))
            other = self.invoke(self.a, "--state-dir", self.root / "extra", status=1)
            self.assertIn(b"already running", other)

    def test_agent_kit_and_root_namespace_batching(self):
        kit = self.root / "kit"
        kit.mkdir()
        for name in ("astra.py", "astra_sync.py"):
            shutil.copyfile(ROOT / "scripts" / name, kit / name)
        env = {"ASTRA_TOKEN_FILE": str(self.root / "tokens/agent.token")}
        options = ["--subtree", "", "--branch", "main"]
        self.a.mkdir()
        for i in range(258):
            (self.a / f"shot {i}").mkdir()
        result = self.invoke(
            self.a, *options, "--import-existing", env=env, target=[kit / "astra_sync.py"]
        )
        self.assertEqual(result["created_remote_dirs"], 258)
        self.assertEqual(len(self.api.tree("main")["entries"]), 258)
        self.assertEqual(self.api.head("shots"), self.main)
        for folder in self.a.iterdir():
            folder.rmdir()
        result = self.invoke(self.a, *options, env=env, target=[kit / "astra_sync.py"])
        self.assertEqual(result["deleted_remote"], 258)
        self.assertEqual(self.api.tree("main")["entries"], [])

    def test_metadata_protects_nonempty_folders_and_case_collisions_fail_closed(self):
        self.invoke(self.a)
        (self.a / "work").mkdir()
        self.invoke(self.a)
        self.invoke(self.b)
        hidden = self.b / "work/.DS_Store"
        hidden.write_bytes(b"Finder")
        (self.a / "work").rmdir()
        self.invoke(self.a)
        self.invoke(self.b)
        self.assertEqual(hidden.read_bytes(), b"Finder")
        self.assertEqual(self.paths(), {"work"})
        self.api.json("apply", {
            "branch": "shots", "base": self.api.head("shots"), "message": "Ambiguous names",
            "ops": [{"op": "mkdir", "path": "work/" + name} for name in ("Project", "project")],
        })
        self.assertIn(b"ambiguous", self.invoke(self.a, status=1))
        self.assertEqual(list(self.a.iterdir()), [])

    def test_local_edit_arriving_during_download_becomes_a_conflict_copy(self):
        self.seed()
        (self.b / "note.txt").write_bytes(b"remote")
        self.invoke(self.b)
        with self.session(self.a) as (sync, api):
            original = api.read
            edited = False

            def race(*args, **kwargs):
                nonlocal edited
                original(*args, **kwargs)
                if not edited:
                    edited = True
                    (self.a / "note.txt").write_bytes(b"late")

            with patch.object(api, "read", side_effect=race):
                result = sync.once(api)
        self.assertEqual((self.a / "note.txt").read_bytes(), b"remote")
        self.assertEqual((self.a / result["conflicts"][0]).read_bytes(), b"late")
        self.assertEqual(list(self.a.glob(".astra-sync-*")), [])

    def test_concurrent_writer_invalidates_plan_without_clobbering_either_version(self):
        self.seed()
        (self.a / "note.txt").write_bytes(b"alpha")
        (self.b / "note.txt").write_bytes(b"beta")
        with self.session(self.a) as (sync, api):
            original = api.json
            stale = True

            def race(route, *args, **kwargs):
                nonlocal stale
                if stale and route == "uploads":
                    stale = False
                    self.invoke(self.b)
                return original(route, *args, **kwargs)

            with patch.object(api, "json", side_effect=race):
                result = sync.once(api)
        self.assertFalse(stale)
        self.assertEqual((self.a / "note.txt").read_bytes(), b"beta")
        self.assertEqual((self.a / result["conflicts"][0]).read_bytes(), b"alpha")
        self.invoke(self.b)
        self.assertEqual((self.b / result["conflicts"][0]).read_bytes(), b"alpha")

    def test_restart_resumes_partial_upload_and_recognizes_lost_commit(self):
        self.invoke(self.a)
        source = self.a / "chunked"
        source.write_bytes(b"d" * (astra.BLOCK + 31))
        with self.session(self.a) as (sync, api):
            original = api.request

            def crash(method, *args, **kw):
                result = original(method, *args, **kw)
                if method == "PUT":
                    raise SystemExit(66)
                return result

            with patch.object(api, "request", side_effect=crash), self.assertRaises(SystemExit):
                sync.once(api)
        self.assertEqual(self.meter()["upload_bytes"], astra.BLOCK)
        self.invoke(self.a)
        self.assertEqual(self.meter()["upload_bytes"], source.stat().st_size)
        source.write_bytes(b"revision")
        transfer = astra.transfer

        def lose_ack(*args):
            transfer(*args)
            raise SystemExit(66)

        with (
            self.session(self.a) as (sync, api),
            patch.object(astra, "transfer", side_effect=lose_ack),
            self.assertRaises(SystemExit),
        ):
            sync.once(api)
        source.write_bytes(b"last")
        before = self.meter()
        self.assertEqual(self.invoke(self.a)["conflicts"], [])
        self.assertEqual(self.meter()["upload_bytes"], before["upload_bytes"] + 4)
        self.assertEqual(self.meter()["file_bytes"], 0)
        self.invoke(self.b)
        self.assertEqual((self.b / "chunked").read_bytes(), b"last")

    def test_lost_metadata_acknowledgement_replans_without_replaying_the_move(self):
        self.seed()
        (self.a / "note.txt").rename(self.a / "moved")
        before = self.meter()
        with self.session(self.a) as (sync, api):
            original = api.json
            calls = []

            def drop(route, *args, **kwargs):
                result = original(route, *args, **kwargs)
                if route == "apply":
                    calls.append(result)
                    raise astra.Interrupted("lost response")
                return result

            with patch.object(api, "json", side_effect=drop):
                sync.once(api)
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.paths(), {"work", "work/moved"})
        self.assertEqual(self.meter(), before)

    def test_process_death_during_local_replacement_and_conflict_publication(self):
        self.seed()
        points = [("rename", "old"), ("link", "new"), ("link", "old")]
        for i, (method, trigger) in enumerate(points):
            body = f"remote {i}".encode()
            (self.b / "note.txt").write_bytes(body)
            self.invoke(self.b)
            if i == 2:
                (self.a / "note.txt").write_bytes(b"local version")
            self.interrupt_operation(method, trigger)
            self.invoke(self.a)
            self.assertEqual((self.a / "note.txt").read_bytes(), body)
            self.assertEqual(list(self.a.glob(".astra-sync-*")), [])
        self.invoke(self.b)
        copies = list(self.b.glob("*conflict*"))
        self.assertEqual(len(copies), 1)
        self.assertEqual(copies[0].read_bytes(), b"local version")

    def test_interrupted_over_limit_move_then_delete_preserves_new_edit(self):
        self.seed(b"x" * 4097)
        limited = ["--max-file-bytes", "4096"]
        (self.b / "note.txt").rename(self.b / "next.mov")
        self.invoke(self.b)
        before = self.meter()
        self.interrupt_operation("rename", "old", *limited)
        displaced, = self.a.glob(".astra-sync-*/old")
        self.assertEqual(displaced.read_bytes(), b"x" * 4097)
        self.assertEqual((self.a / "next.mov").read_bytes(), displaced.read_bytes())
        self.assertEqual(self.meter(), before)

        (self.b / "next.mov").unlink()
        self.invoke(self.b)
        self.editor_save(self.a / "next.mov", b"late edit")
        result = self.invoke(self.a, *limited)
        self.assertEqual((result["uploaded"], result["deleted_remote"]), (1, 0))
        self.assertEqual(self.invoke(self.a, *limited)["commit"], result["commit"])
        self.invoke(self.b)
        for folder in (self.a, self.b):
            self.assertEqual(list(folder.iterdir()), [folder / "next.mov"])
            self.assertEqual((folder / "next.mov").read_bytes(), b"late edit")

    def test_removing_stale_copy_during_interrupted_move_cannot_delete_both_names(self):
        self.invoke(self.a)
        original = self.a / "first.mov"
        original.write_bytes(b"x" * 4097)
        limited = ["--max-file-bytes", "4096"]
        self.invoke(self.a, *limited)

        def peer_move(old, new):
            return self.api.json("apply", {
                "branch": "shots", "base": self.api.head("shots"), "message": "peer rename",
                "ops": [{"op": "rename", "path": "work/" + old, "to": "work/" + new}],
            })["commit"]

        peer_move("first.mov", "next.mov")
        # F(next.mov) is committed, but the source still awaits removal.
        self.interrupt_operation("unlink", "new", *limited)
        self.assertEqual((self.a / "next.mov").read_bytes(), original.read_bytes())
        original.unlink()
        restored = peer_move("next.mov", "first.mov")
        result = self.invoke(self.a, *limited)
        self.assertEqual((result["deleted_remote"], result["deleted_local"]), (0, 0))
        self.assertEqual(result["commit"], restored)
        self.assertEqual(self.paths(), {"work", "work/first.mov"})
        self.assertEqual(list(self.a.iterdir()), [original])
        self.assertEqual(original.read_bytes(), b"x" * 4097)
        original.unlink()
        self.assertEqual(self.invoke(self.a, *limited)["deleted_remote"], 1)

    def test_reuse_transaction_rollback_and_deferred_revert(self):
        self.seed(b"large")
        limited = ["--max-file-bytes", "4"]
        (self.b / "note.txt").rename(self.b / "next.mov")
        self.invoke(self.b)
        code = """
import os, sys
sys.path.insert(0, sys.argv.pop(1))
from scripts import astra_sync
put = astra_sync.Ledger.put
def interrupt(self, key, value):
    put(self, key, value)
    if key == "Fnext.mov":
        os._exit(67)
astra_sync.Ledger.put = interrupt
sys.exit(astra_sync.main())
"""
        self.invoke(self.a, *limited, status=67, target=["-c", code, ROOT])
        with self.session(self.a) as (sync, _):
            self.assertEqual(set(sync.ledger.rows("F")), {"note.txt"})
            self.assertNotIn("moved_to", sync.ledger.get("Fnote.txt"))
            sync.folder.recover()
            self.assertEqual(sync.ledger.get("Fnote.txt")["moved_to"], "next.mov")
            self.assertIsNotNone(sync.ledger.get("Fnext.mov"))

        for path in ("note.txt", "next.mov"):
            (self.a / path).unlink()
        (self.b / "next.mov").rename(self.b / "note.txt")
        tip = self.invoke(self.b)["commit"]
        self.assertEqual(self.invoke(self.a, *limited)["skipped"], ["note.txt"])
        (self.a / "note.txt").write_bytes(b"new local footage")
        result = self.invoke(self.a, *limited)
        self.assertEqual(result["commit"], tip)
        self.assertEqual(result["deferred_conflicts"], ["note.txt"])

    @unittest.skipUnless(sys.platform == "darwin", "local Finder tags")
    def test_second_peer_rename_after_interrupted_reuse_keeps_tags_and_mode(self):
        self.seed(b"x" * 4097)
        limited = ["--max-file-bytes", "4096"]
        key = "com.apple.metadata:_kMDItemUserTags"
        tag = plistlib.dumps(["review\n6"], fmt=plistlib.FMT_BINARY)
        self.put_xattr(self.a / "note.txt", key, tag)
        (self.a / "note.txt").chmod(0o400)
        (self.b / "note.txt").rename(self.b / "next.mov")
        self.invoke(self.b)
        before = self.meter()
        self.interrupt_operation("link", "new", *limited)
        for name in ("note.txt", "next.mov"):
            self.assertEqual(self.read_xattr(self.a / name, key), tag)

        (self.b / "next.mov").rename(self.b / "final.mov")
        tip = self.invoke(self.b)["commit"]
        self.assertEqual(self.invoke(self.a, *limited)["commit"], tip)
        self.assertEqual(self.meter(), before)
        final = self.a / "final.mov"
        self.assertEqual(list(self.a.iterdir()), [final])
        self.assertEqual(final.read_bytes(), b"x" * 4097)
        self.assertEqual((stat.S_IMODE(final.stat().st_mode), self.read_xattr(final, key)), (0o400, tag))

    def test_move_chain_survives_cleanup_of_intermediate_name_first(self):
        self.seed()
        limited = ["--max-file-bytes", "1"]
        (self.a / "note.txt").chmod(0o400)
        before = self.meter()
        for old, new, stop in (("note.txt", "a", "new"), ("a", "b", "old")):
            (self.b / old).rename(self.b / new)
            self.invoke(self.b)
            self.interrupt_operation("unlink", stop, *limited)
        self.assertFalse((self.a / "a").exists())
        self.assertTrue((self.a / "note.txt").exists())
        (self.b / "b").rename(self.b / "c")
        tip = self.invoke(self.b)["commit"]
        self.assertEqual(self.invoke(self.a, *limited)["commit"], tip)
        self.assertEqual(self.meter(), before)
        self.assertEqual(list(self.a.iterdir()), [self.a / "c"])
        self.assertEqual(stat.S_IMODE((self.a / "c").stat().st_mode), 0o400)

    def interrupt_operation(self, method, trigger, *options):
        code = f"""
import os, sys
sys.path.insert(0, sys.argv.pop(1))
from scripts import astra_sync
real = os.{method}
def crash(*args, **kw):
    result = real(*args, **kw)
    if args[int('{method}' == 'rename')] == '{trigger}':
        os._exit(67)
    return result
os.{method} = crash
sys.exit(astra_sync.main())
"""
        self.invoke(self.a, *options, status=67, target=["-c", code, ROOT])
        self.assertEqual(len(list(self.a.glob(".astra-sync-*"))), 1)

    def test_foreground_reconnects_after_offline_edit(self):
        self.seed()
        (self.a / "note.txt").write_text("offline")
        calls = []
        actual = astra_sync.Sync.once

        def offline(sync, api):
            calls.append(1)
            if len(calls) == 1:
                raise astra.Interrupted("simulated disconnect")
            return actual(sync, api)

        with (
            patch.dict(os.environ, self.env),
            patch.object(astra_sync.Sync, "once", offline),
            patch.object(astra_sync, "time") as timer,
            contextlib.redirect_stdout(io.StringIO()) as output,
            contextlib.redirect_stderr(io.StringIO()) as errors,
        ):
            timer.sleep.side_effect = [None, KeyboardInterrupt()]
            self.assertEqual(astra_sync.main([str(self.a), "--subtree", "work"]), 130)
        self.assertIn("retrying", errors.getvalue())
        self.assertEqual(json.loads(output.getvalue())["uploaded"], 1)
        self.invoke(self.b)
        self.assertEqual((self.b / "note.txt").read_text(), "offline")

    @staticmethod
    def editor_save(path, data):
        temp = path.with_name("." + path.name + ".tmp")
        with temp.open("xb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)

    def test_save_between_upload_check_and_open_replans(self):
        self.seed()
        note = self.a / "note.txt"
        for save, final in ((self.editor_save, b"atomic"), (Path.write_bytes, b"in place")):
            with self.subTest(save=save.__name__), self.session(self.a) as (sync, api):
                note.write_bytes(b"draft")
                before = self.meter()["upload_bytes"]
                unchanged = sync.folder.unchanged
                saved = False

                def race(path, row):
                    nonlocal saved
                    unchanged(path, row)
                    if path == note.name and not saved:
                        saved = True
                        save(note, final)

                with patch.object(sync.folder, "unchanged", race):
                    result = sync.once(api)
                self.assertTrue(saved)
                self.assertEqual(result["conflicts"], [])
                self.assertEqual(self.meter()["upload_bytes"] - before, len(final))
                self.invoke(self.b)
                self.assertEqual((self.b / note.name).read_bytes(), final)

    def test_upload_open_distinguishes_disappearance_from_errors_and_links(self):
        with self.session(self.a) as (sync, api):
            sync.once(api)
            note = self.a / "note.txt"
            note.write_bytes(b"draft")
            regular = astra.regular
            for change, error in (
                (lambda: os.link(note, self.root / "alias"), astra.Error),
                (note.unlink, astra.Conflict),
            ):
                local, _ = sync.folder.scan({}, api.token_stat)

                def race(*args, **kwargs):
                    change()
                    return regular(*args, **kwargs)

                with patch.object(astra, "regular", race), self.assertRaises(error) as caught:
                    sync.publish({note.name}, local)
                self.assertIs(type(caught.exception), error)
                (self.root / "alias").unlink(missing_ok=True)

            note.write_bytes(b"draft")
            local, _ = sync.folder.scan({}, api.token_stat)
            for error in PermissionError, FileNotFoundError, OSError:
                with patch.object(astra, "regular", side_effect=error), self.assertRaises(error):
                    sync.publish({note.name}, local)

            @contextlib.contextmanager
            def replaced_after_open(*args, **kwargs):
                with regular(*args, **kwargs) as stream:
                    self.editor_save(note, b"latest")
                    yield stream

            with patch.object(astra, "regular", replaced_after_open), self.assertRaises(astra.Conflict):
                sync.publish({note.name}, local)
            self.assertEqual(sync.ledger.rows("U"), {})
            self.assertEqual(self.meter()["upload_bytes"], 0)

    def test_offline_atomic_saves_keep_both_versions_and_editor_metadata(self):
        self.seed()
        hidden = self.a / ".DS_Store"
        hidden.write_bytes(b"Finder")
        self.editor_save(self.b / "note.txt", b"peer")
        self.invoke(self.b)
        self.editor_save(self.a / "note.txt", b"mine")
        (self.a / "note.txt").chmod(0o640)
        outcome = self.invoke(self.a)
        self.assertEqual(len(outcome["conflicts"]), 1)
        sibling = outcome["conflicts"][0]
        self.invoke(self.b)
        for folder in (self.a, self.b):
            self.assertEqual((folder / "note.txt").read_bytes(), b"peer")
            self.assertEqual((folder / sibling).read_bytes(), b"mine")
        self.assertEqual(stat.S_IMODE((self.a / sibling).stat().st_mode), 0o640)
        self.assertEqual(hidden.read_bytes(), b"Finder")
        self.assertEqual(self.paths(), {"work", "work/note.txt", "work/" + sibling})

    def test_interrupted_incoming_copy_does_not_undo_peer_revert(self):
        self.seed()
        self.editor_save(self.b / "note.txt", b"intermediate")
        self.invoke(self.b)
        self.interrupt_operation("link", "new")
        self.editor_save(self.b / "note.txt", b"base")
        reverted = self.invoke(self.b)["commit"]
        reply = self.invoke(self.a)
        self.assertEqual((self.a / "note.txt").read_bytes(), b"base")
        self.assertEqual(reply["commit"], reverted)
        self.assertEqual(reply["uploaded"], 0)
        self.assertEqual(list(self.a.glob(".astra-sync-*")), [])

    def test_interrupted_conflict_does_not_delete_peer_revert(self):
        self.seed()
        self.editor_save(self.b / "note.txt", b"intermediate")
        self.invoke(self.b)
        self.editor_save(self.a / "note.txt", b"mine")
        self.interrupt_operation("link", "old")
        self.editor_save(self.b / "note.txt", b"base")
        self.invoke(self.b)
        self.interrupt_operation("unlink", "old")
        reply = self.invoke(self.a)
        self.assertEqual(reply["deleted_remote"], 0)
        self.invoke(self.b)
        for folder in (self.a, self.b):
            self.assertEqual((folder / "note.txt").read_bytes(), b"base")
            self.assertEqual([f.read_bytes() for f in folder.glob("*conflict*")], [b"mine"])
            self.assertEqual(list(folder.glob(".astra-sync-*")), [])

    def test_interrupted_conflict_can_accept_an_edit_to_the_saved_copy(self):
        self.seed()
        self.editor_save(self.b / "note.txt", b"peer")
        self.invoke(self.b)
        self.editor_save(self.a / "note.txt", b"mine")
        self.interrupt_operation("link", "old")
        (sibling,) = self.a.glob("*conflict*")
        sibling.write_bytes(b"edited after interruption")
        self.invoke(self.a)
        self.invoke(self.b)
        for folder in (self.a, self.b):
            self.assertEqual((folder / "note.txt").read_bytes(), b"peer")
            self.assertEqual((folder / sibling.name).read_bytes(), b"edited after interruption")
            self.assertEqual(list(folder.glob(".astra-sync-*")), [])

    def test_atomic_editor_save_after_interrupted_install_preserves_both(self):
        self.seed()
        self.editor_save(self.b / "note.txt", b"peer")
        self.invoke(self.b)
        self.interrupt_operation("link", "new")
        self.editor_save(self.a / "note.txt", b"local unsynced")
        self.editor_save(self.b / "note.txt", b"peer unsynced")
        self.invoke(self.b)
        self.invoke(self.a)
        self.invoke(self.b)
        for folder in (self.a, self.b):
            self.assertEqual((folder / "note.txt").read_bytes(), b"peer unsynced")
            self.assertEqual([f.read_bytes() for f in folder.glob("*conflict*")], [b"local unsynced"])
            self.assertEqual(list(folder.glob(".astra-sync-*")), [])

    def test_recovery_keeps_an_unknown_displaced_file_and_racing_editor_save(self):
        self.seed()
        self.editor_save(self.b / "note.txt", b"peer")
        self.invoke(self.b)
        self.interrupt_operation("link", "new")
        self.editor_save(self.a / "note.txt", b"race")
        (old,) = self.a.glob(".astra-sync-*/old")
        before = old.stat()
        old.write_bytes(b"mine")
        os.utime(old, ns=(before.st_atime_ns, before.st_mtime_ns))
        self.assertIn(b"manual recovery", self.invoke(self.a, status=1))
        self.assertEqual(old.read_bytes(), b"mine")
        self.assertEqual((self.a / "note.txt").read_bytes(), b"race")
        self.assertEqual((self.b / "note.txt").read_bytes(), b"peer")

    @staticmethod
    def same_time_edit(path):
        st = path.stat()
        with path.open("r+b") as stream:
            stream.write(b"mine")
            stream.flush()
            os.utime(stream.fileno(), ns=(st.st_atime_ns, st.st_mtime_ns))
            os.fsync(stream.fileno())

    def simultaneous_save(self, phase):
        self.seed()
        left, right = self.a / "note.txt", self.b / "note.txt"
        if phase == "delete":
            right.unlink()
        else:
            right.write_bytes(b"peer")
        self.invoke(self.b)
        calls = []
        rename, link = os.rename, os.link

        def move(src, dst, **kw):
            if phase != "install" and dst == "old" and not calls:
                self.same_time_edit(left)
                calls.append(phase)
            return rename(src, dst, **kw)

        def install(src, dst, **kw):
            link(src, dst, **kw)
            if phase == "install" and src == "new" and not calls:
                self.same_time_edit(left)
                calls.append(phase)

        with self.session(self.a) as (sync, api):
            with patch.object(os, "rename", move), patch.object(os, "link", install):
                sync.once(api)
            self.assertEqual(calls, [phase])
            reply = sync.once(api)
            if phase == "install":
                self.assertEqual(reply["uploaded"], 1)
        self.invoke(self.b)
        expected = {b"mine"} if phase != "replace" else {b"peer", b"mine"}
        for folder in self.a, self.b:
            self.assertEqual({p.read_bytes() for p in folder.iterdir()}, expected)

    def test_same_size_save_with_restored_mtime_before_delete(self):
        self.simultaneous_save("delete")

    def test_same_size_save_with_restored_mtime_before_replace(self):
        self.simultaneous_save("replace")

    def test_same_size_save_with_restored_mtime_during_install(self):
        self.simultaneous_save("install")

    def stop_after_install(self, done):
        self.seed()
        (self.b / "note.txt").write_bytes(b"peer")
        self.invoke(self.b)
        if not done:
            self.interrupt_operation("link", "new")
            return
        # Crash after committing the baseline but before unlinking the old inode.
        code = """
import os, sys
sys.path.insert(0, sys.argv.pop(1))
from scripts import astra_sync
unlink = os.unlink
def crash(name, **kwargs):
    if name == 'old':
        os._exit(67)
    unlink(name, **kwargs)
os.unlink = crash
sys.exit(astra_sync.main())
"""
        self.invoke(self.a, status=67, target=["-c", code, ROOT])

    def edit_displaced(self, done):
        self.stop_after_install(done)
        (old,) = self.a.glob(".astra-sync-*/old")
        self.same_time_edit(old)
        self.assertIn(b"manual recovery", self.invoke(self.a, status=1))
        self.assertEqual(old.read_bytes(), b"mine")
        self.assertEqual((self.a / "note.txt").read_bytes(), b"peer")

    def test_recovery_preserves_displaced_edits_before_commit(self):
        self.edit_displaced(False)

    def test_recovery_preserves_displaced_edits_after_commit(self):
        self.edit_displaced(True)

    def edit_installed(self, done):
        self.stop_after_install(done)
        self.same_time_edit(self.a / "note.txt")
        (self.b / "note.txt").write_bytes(b"last")
        self.invoke(self.b)
        self.invoke(self.a)
        self.invoke(self.b)
        for folder in self.a, self.b:
            self.assertEqual({p.read_bytes() for p in folder.iterdir()}, {b"last", b"mine"})

    def test_recovery_preserves_installed_edits_before_commit(self):
        self.edit_installed(False)

    def test_recovery_preserves_installed_edits_after_commit(self):
        self.edit_installed(True)

    def test_recovery_rechecks_before_losing_a_changed_inode(self):
        self.seed()
        (self.b / "note.txt").write_bytes(b"peer")
        self.invoke(self.b)
        self.interrupt_operation("rename", "old")
        (old,) = self.a.glob(".astra-sync-*/old")
        self.same_time_edit(old)
        self.invoke(self.a)
        self.invoke(self.b)
        for folder in self.a, self.b:
            self.assertEqual({p.read_bytes() for p in folder.iterdir()}, {b"peer", b"mine"})

    def at_displacement(self, action):
        self.seed()
        (self.b / "note.txt").write_bytes(b"peer")
        self.invoke(self.b)
        rename = os.rename
        calls = []

        def move(src, dst, **kwargs):
            if dst == "old" and not calls:
                calls.append(1)
                action(self.a / "note.txt")
            return rename(src, dst, **kwargs)

        with self.session(self.a) as (sync, api), patch.object(os, "rename", move):
            sync.once(api)
        self.assertEqual(calls, [1])

    def test_read_only_change_at_displacement_is_respected(self):
        self.at_displacement(lambda path: path.chmod(0o400))
        target = self.a / "note.txt"
        self.assertEqual(target.read_bytes(), b"peer")
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o400)

    def protect_at_displacement(self, key, value):
        with self.assertRaisesRegex(astra.Error, key):
            self.at_displacement(lambda path: self.put_xattr(path, key, value))
        target = self.a / "note.txt"
        self.assertEqual(target.read_bytes(), b"base")
        self.assertEqual(self.read_xattr(target, key), value)
        self.assertEqual(list(self.a.glob(".astra-sync-*")), [])

    @unittest.skipUnless(sys.platform == "darwin", "macOS file attributes")
    def test_late_quarantine_blocks_replacement(self):
        self.protect_at_displacement("com.apple.quarantine", b"0001;00000000;Astra;")

    @unittest.skipUnless(sys.platform == "darwin", "macOS file attributes")
    def test_late_resource_fork_blocks_replacement(self):
        self.protect_at_displacement("com.apple.ResourceFork", b"private data")

    def test_remote_update_and_rename_preserve_local_mode(self):
        self.seed()
        target = self.a / "note.txt"
        target.chmod(0o555)
        self.editor_save(self.b / "note.txt", b"peer")
        self.invoke(self.b)
        self.invoke(self.a)
        self.assertEqual(target.read_bytes(), b"peer")
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o400)
        (self.b / "note.txt").rename(self.b / "moved.txt")
        self.invoke(self.b)
        self.assertEqual(self.invoke(self.a)["renamed"], 1)
        self.assertEqual(stat.S_IMODE((self.a / "moved.txt").stat().st_mode), 0o400)

    @staticmethod
    def put_xattr(path, key, value):
        if sys.platform == "darwin":
            subprocess.run(["/usr/bin/xattr", "-wx", key, value.hex(), path], check=True)
        else:
            os.setxattr(path, key, value)

    @staticmethod
    def read_xattr(path, key):
        if sys.platform == "darwin":
            proc = subprocess.run(["/usr/bin/xattr", "-px", key, path], check=False, capture_output=True)
            return bytes.fromhex(proc.stdout.decode()) if not proc.returncode else None
        return os.getxattr(path, key) if key in os.listxattr(path) else None

    @unittest.skipUnless(sys.platform == "darwin" or hasattr(os, "setxattr"), "needs xattrs")
    def test_remote_update_and_rename_preserve_private_local_xattr(self):
        self.seed()
        target = self.a / "note.txt"
        key = "user.xdg.tags"
        tag = b"local-only"
        if sys.platform == "darwin":
            key = "com.apple.metadata:_kMDItemUserTags"
            tag = plistlib.dumps(["local-only\n6"], fmt=plistlib.FMT_BINARY)
        self.put_xattr(target, key, tag)
        self.put_xattr(target, "user.astra.untrusted", b"never carry")
        target.chmod(0o400)
        self.editor_save(self.b / "note.txt", b"peer")
        self.invoke(self.b)
        self.invoke(self.a)
        self.assertEqual(self.read_xattr(target, key), tag)
        self.assertIsNone(self.read_xattr(target, "user.astra.untrusted"))
        (self.b / "note.txt").rename(self.b / "moved.txt")
        self.invoke(self.b)
        self.assertEqual(self.invoke(self.a)["renamed"], 1)
        self.assertEqual(self.read_xattr(self.a / "moved.txt", key), tag)
        self.assertIsNone(self.read_xattr(self.b / "moved.txt", key))
        self.assertEqual(stat.S_IMODE((self.a / "moved.txt").stat().st_mode), 0o400)

    @unittest.skipUnless(sys.platform == "darwin", "macOS file attributes")
    def test_local_tag_follows_conflicting_bytes_and_stays_off_the_peer(self):
        self.seed()
        target = self.a / "note.txt"
        self.editor_save(target, b"mine")
        key = "com.apple.metadata:kMDItemFinderComment"
        value = plistlib.dumps("private comment", fmt=plistlib.FMT_BINARY)
        self.put_xattr(target, key, value)
        self.editor_save(self.b / "note.txt", b"peer")
        self.invoke(self.b)
        sibling, = self.invoke(self.a)["conflicts"]
        self.invoke(self.b)
        self.assertEqual(self.read_xattr(self.a / sibling, key), value)
        self.assertIsNone(self.read_xattr(self.b / sibling, key))
        for work in (self.a, self.b):
            self.assertIsNone(self.read_xattr(work / "note.txt", key))
            self.assertEqual((work / "note.txt").read_bytes(), b"peer")
            self.assertEqual((work / sibling).read_bytes(), b"mine")

    @unittest.skipUnless(sys.platform == "darwin", "macOS file attributes")
    def test_duplicate_content_does_not_attach_an_unrelated_tag(self):
        self.seed()
        (self.a / "duplicate").write_bytes(b"base")
        self.invoke(self.a)
        self.invoke(self.b)
        key = "com.apple.metadata:_kMDItemUserTags"
        for old in self.a.iterdir():
            self.put_xattr(old, key, plistlib.dumps([old.name], fmt=plistlib.FMT_BINARY))
        (self.b / "note.txt").rename(self.b / "new")
        (self.b / "duplicate").unlink()
        self.invoke(self.b)
        self.invoke(self.a)
        self.assertEqual((self.a / "new").read_bytes(), b"base")
        self.assertIsNone(self.read_xattr(self.a / "new", key))

    @unittest.skipUnless(sys.platform == "darwin", "macOS file attributes")
    def test_fork_and_quarantine_do_not_disappear_or_follow_other_bytes(self):
        self.seed()
        target = self.a / "note.txt"
        self.editor_save(self.b / "note.txt", b"peer")
        self.invoke(self.b)
        for key, value in (
            ("com.apple.ResourceFork", b"resource-only local data"),
            ("com.apple.quarantine", b"0001;00000000;Astra;"),
        ):
            self.put_xattr(target, key, value)
            self.assertIn(key.encode(), self.invoke(self.a, status=1))
            self.assertEqual(target.read_bytes(), b"base")
            self.assertEqual(self.read_xattr(target, key), value)
            self.assertEqual(list(self.a.glob(".astra-sync-*")), [])
            subprocess.run(["/usr/bin/xattr", "-d", key, target], check=True)
        self.invoke(self.a)
        self.assertEqual(target.read_bytes(), b"peer")

    @unittest.skipUnless(sys.platform == "darwin", "macOS file attributes")
    def test_remote_delete_cannot_discard_an_unsynced_resource_fork(self):
        self.seed()
        target = self.a / "note.txt"
        self.put_xattr(target, "com.apple.ResourceFork", b"unsynced local fork")
        (self.b / "note.txt").unlink()
        self.invoke(self.b)
        self.assertIn(b"ResourceFork", self.invoke(self.a, status=1))
        self.assertEqual(self.read_xattr(target, "com.apple.ResourceFork"), b"unsynced local fork")


if __name__ == "__main__":
    unittest.main(verbosity=2)
