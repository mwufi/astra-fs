"""Interrupted upload recovery with two clients and a branch/subtree-scoped grant."""

import contextlib
import hashlib
import io
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_astra_sync as peer
from bridges.cloud.staging import Staging
from scripts import astra, astra_auth, astra_sync


class Stopped(Exception):
    pass


class SyncReceipts(unittest.TestCase):
    def setUp(self):
        self.lab = peer.SyncTest()
        self.addCleanup(self.lab.doCleanups)
        self.lab.setUp()
        self.lab.seed()
        self.name = "épreuve.txt"
        self.local = self.lab.a / self.name
        self.other = self.lab.b / self.name

    def interrupt(self, phase="expired", data=b"mine", *, legacy=False, count=1):
        """Stop after the conditional publication and before the client's ledger commit."""
        self.local.write_bytes(data)
        saved = []
        complete = Staging._complete

        def finish(stage, key, receipt):
            saved.append((stage, key, receipt))
            if phase == "before":
                raise OSError("interrupted before recording the receipt")
            complete(stage, key, receipt)

        with self.lab.session(self.lab.a) as (worker, api):
            request = api.json

            def stop(route, *args, **kwargs):
                if not route.endswith("/commit") or len(saved) < count - 1:
                    return request(route, *args, **kwargs)
                with contextlib.suppress(astra.Interrupted):
                    request(route, *args, **kwargs)
                raise Stopped

            with (
                contextlib.redirect_stderr(io.StringIO()),
                patch.object(Staging, "_complete", finish),
                patch.object(api, "json", stop),
                self.assertRaises(Stopped),
            ):
                worker.once(api)
            stage, key, receipt = saved[-1]
            pending = worker.ledger.rows("U")[self.name]
            self.assertEqual(pending["id"], key)
            self.assertEqual(len(saved), count)
            if legacy:
                del pending["id"]
                with worker.ledger.db:
                    worker.ledger.put("U" + self.name, pending)
        self.assertEqual(self.lab.api.head("shots"), receipt)
        if phase == "expired":
            with stage.lock, stage.db:
                for _, upload, _ in saved:
                    stage.db.execute("UPDATE uploads SET updated=0 WHERE id=?", (upload,))
            stage.collect()
        return receipt

    def delete_at_peer(self):
        self.lab.invoke(self.lab.b)
        self.other.unlink()
        return self.lab.invoke(self.lab.b)["commit"]

    def check_delete(self):
        deleted = self.delete_at_peer()

        def pause(pin, plan, *_):
            self.assertEqual(pin, deleted)
            self.assertEqual(plan.deletes_here, [self.name])
            self.assertFalse(plan.put)
            raise Stopped

        with self.lab.session(self.lab.a) as (worker, api):
            worker.before_apply = pause
            with self.assertRaises(Stopped):
                worker.once(api)
            self.assertFalse(worker.ledger.rows("U"))
        self.assertTrue(self.local.exists())
        result = self.lab.invoke(self.lab.a)
        self.assertEqual((result["uploaded"], result["deleted_local"]), (0, 1))
        self.assertFalse(self.local.exists())
        self.assertEqual(self.lab.api.head("shots"), deleted)

    def test_lost_publication_ack_before_receipt(self):
        self.interrupt("before")
        self.check_delete()

    def test_expired_receipt_after_peer_delete(self):
        self.interrupt()
        self.check_delete()

    def test_pre_upgrade_ledger_and_empty_file(self):
        self.interrupt(data=b"", legacy=True)
        self.check_delete()

    def test_same_size_peer_replacement_uses_original_upload_as_baseline(self):
        self.interrupt()
        self.lab.invoke(self.lab.b)
        self.other.write_bytes(b"peer")
        tip = self.lab.invoke(self.lab.b)["commit"]
        result = self.lab.invoke(self.lab.a)
        self.assertEqual((result["conflicts"], result["uploaded"]), ([], 0))
        self.assertEqual(self.local.read_bytes(), b"peer")
        self.assertEqual(result["commit"], tip)

    def test_later_local_edit_is_not_the_bytes_accepted_by_the_peer(self):
        self.interrupt()
        self.delete_at_peer()
        self.lab.editor_save(self.local, b"next")
        result = self.lab.invoke(self.lab.a)
        self.assertEqual((result["conflicts"], result["uploaded"]), ([], 1))
        self.lab.invoke(self.lab.b)
        self.assertEqual(self.other.read_bytes(), b"next")

    def test_viewer_cannot_consume_pending_upload(self):
        self.interrupt()
        tip = self.delete_at_peer()
        with self.lab.session(self.lab.a) as (worker, api), contextlib.closing(
            astra.Gateway(api.origin, self.lab.root / "tokens/viewer.token")
        ) as viewer:
            with patch.object(viewer, "json", wraps=viewer.json) as calls:
                with self.assertRaisesRegex(astra.Error, "writable branch"):
                    worker.once(viewer)
                calls.assert_called_once_with("access")
            self.assertIn(self.name, worker.ledger.rows("U"))
        self.assertEqual(self.local.read_bytes(), b"mine")
        self.assertEqual(self.lab.api.head("shots"), tip)

    def test_expired_grant_and_receipt_after_peer_delete(self):
        grant = self.lab.root / "temporary"
        token = str(grant / "temporary.token")
        data = hashlib.shake_256(b"phase17-big").digest(8 << 20)
        # Issue and use the short-lived grant ten minutes before the peer deletion.
        with patch.object(astra_auth, "time") as clock, contextlib.redirect_stdout(io.StringIO()):
            clock.time.return_value = time.time() - 600
            self.assertEqual(astra_auth.main([
                "add", "--name", "temporary", "--branch", "shots", "--subtree", "work",
                "--expires-in", "300", "--auth-file", str(self.lab.root / "clients.json"),
                "--output-dir", str(grant),
            ]), 0)
            with patch.dict(self.lab.env, ASTRA_TOKEN_FILE=token):
                accepted = self.interrupt(data=data)
        tip = self.delete_at_peer()
        with (
            patch.dict(self.lab.env, ASTRA_TOKEN_FILE=token),
            self.lab.session(self.lab.a) as (worker, api),
        ):
            pending = worker.ledger.rows("U")
            with patch.object(api, "json", wraps=api.json) as calls, self.assertRaisesRegex(
                astra.Error, "HTTP 401"
            ):
                worker.once(api)
            calls.assert_called_once_with("access")
            self.assertEqual(worker.ledger.rows("U"), pending)
        self.assertEqual(self.local.read_bytes(), data)
        self.assertEqual(self.lab.api.head("shots"), tip)

        # A different grant for the same scope can verify the original upload.
        with self.lab.session(self.lab.a) as (worker, api):
            with patch.object(api, "read", wraps=api.read) as reads:
                result = worker.once(api)
            reads.assert_called_once()
            self.assertEqual(reads.call_args.args[:2], (accepted, "work/" + self.name))
            self.assertFalse(worker.ledger.rows("U"))
        self.assertEqual((result["uploaded"], result["deleted_local"]), (0, 1))
        self.assertFalse(self.local.exists())
        self.assertEqual(self.lab.api.head("shots"), tip)

    def test_history_gap_preserves_intent_and_local_edit_for_retry(self):
        self.interrupt()
        tip = self.delete_at_peer()
        self.lab.editor_save(self.local, b"next")
        with self.lab.session(self.lab.a) as (worker, api):
            request = api.json
            history = []

            def truncate(route, *args, **kwargs):
                reply = request(route, *args, **kwargs)
                if route.startswith("log?"):
                    history.append(route)
                    reply["commits"] = reply["commits"][:1]
                return reply

            with patch.object(api, "json", truncate), self.assertRaisesRegex(
                astra_sync.HistoryChanged, "continuity"
            ):
                worker.once(api)
            self.assertEqual(history, [f"log?ref={tip}&limit=64"])
            self.assertIn(self.name, worker.ledger.rows("U"))
            self.assertEqual(self.local.read_bytes(), b"next")
            self.assertEqual(api.head("shots"), tip)
        self.assertEqual(self.lab.invoke(self.lab.a)["uploaded"], 1)

    def test_expired_chain_shares_one_history_request(self):
        (self.lab.a / "first").write_bytes(b"first")
        tip = self.interrupt(count=2)
        with self.lab.session(self.lab.a) as (worker, api):
            self.assertEqual(len(worker.ledger.rows("U")), 2)
            with patch.object(api, "json", wraps=api.json) as calls:
                result = worker.once(api)
            logs = [c.args[0] for c in calls.call_args_list if c.args[0].startswith("log?")]
            self.assertEqual(logs, [f"log?ref={tip}&limit=64"])
            self.assertEqual(result["uploaded"], 0)
            self.assertFalse(worker.ledger.rows("U"))

    def test_competing_same_size_upload_and_inconsistent_history(self):
        self.local.write_bytes(b"mine")
        self.other.write_bytes(b"peer")
        with self.lab.session(self.lab.a) as (worker, api):
            request = api.json

            def race(route, *args, **kwargs):
                if route == "uploads":
                    self.lab.invoke(self.lab.b)
                    raise Stopped
                return request(route, *args, **kwargs)

            with patch.object(api, "json", race), self.assertRaises(Stopped):
                worker.once(api)
            upload = worker.ledger.rows("U")[self.name]["id"]
            tip = api.head("shots")

            def inconsistent(route, *args, **kwargs):
                reply = request(route, *args, **kwargs)
                if route.startswith("log?"):
                    reply["commits"][0]["message"] = "Astra folder sync\n\nAstra-Upload: " + upload
                return reply

            with (
                patch.object(api, "json", inconsistent),
                self.assertRaisesRegex(astra.Error, "retry"),
            ):
                worker.once(api)
            self.assertIn(self.name, worker.ledger.rows("U"))
            self.assertEqual(self.local.read_bytes(), b"mine")
            self.assertEqual(api.head("shots"), tip)
        result = self.lab.invoke(self.lab.a)
        self.assertEqual(self.local.read_bytes(), b"peer")
        [copy] = result["conflicts"]
        self.assertEqual((self.lab.a / copy).read_bytes(), b"mine")

    def test_multichunk_verification_respects_download_limit(self):
        data = hashlib.shake_256(b"phase17-big").digest(8 << 20)
        self.interrupt(data=data)
        tip = self.lab.api.head("shots")
        before = self.lab.meter()["file_bytes"]
        with self.lab.session(self.lab.a) as (worker, api):
            worker.args.max_file_bytes = 1
            with self.assertRaisesRegex(astra.Error, "download limit"):
                worker.once(api)
            self.assertIn(self.name, worker.ledger.rows("U"))
            self.assertEqual(self.lab.meter()["file_bytes"], before)
            worker.args.max_file_bytes = len(data)
            self.assertEqual(worker.once(api)["commit"], tip)
            self.assertFalse(worker.ledger.rows("U"))
        self.assertEqual(self.lab.meter()["file_bytes"] - before, len(data))


if __name__ == "__main__":
    unittest.main(verbosity=2)
