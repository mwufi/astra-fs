"""Exercise the opt-in working-folder pull with a native loopback gateway, no mounts."""

import contextlib
import hashlib
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
import test_gateway_small as small
from scripts import astra, astra_sync as sync


@unittest.skipUnless(os.getenv("DRIFT_BIN"), "requires native DRIFT_BIN")
class FirstPull(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.lab = small.SmallGateway()
        self.stack.callback(self.lab.doCleanups)
        self.lab.setUp()
        self.pin = self.lab.base.id
        self.work = self.lab.root / "ordinary"

    def publish(self, **files):
        pack = small.Packer({}, self.lab.repo.io.put)
        rows = dict(self.lab.base.entries, work=dict(kind="dir", mode=0o700, mtime=0))
        rows["outside"] = small.file(pack.add(b"unselected"))
        for name, data in files.items():
            parts = data if isinstance(data, tuple) else (data,)
            rows["work/" + name] = small.file(*(pack.add(p) for p in parts if p))
        pack.flush()
        self.pin = self.lab.repo.publish("main", self.pin, rows, {}).id
        return self.pin

    def connect(self, *flags, enabled=True, **options):
        self.stack.enter_context(self.lab.serve(enabled=enabled))
        url = f"http://127.0.0.1:{self.lab.server.server_port}"
        token = (self.lab.root / "tokens/agent.token").read_text().strip()
        self.api = self.stack.enter_context(contextlib.closing(astra.Gateway.session(url, token)))
        self.api.read_timeout = 12
        args = sync.arguments([str(self.work), "--subtree", "work", "--state-dir",
                               str(self.lab.root / "ledger"), *flags])
        folder = self.stack.enter_context(sync.workspace(args, url, pipe_token=True))
        return sync.Sync(args, folder, **options)

    def test_initial_batch_respects_plan_pin_and_download_limit(self):
        files = {"b": b"b", "é": b"utf8", "a": b"a", "empty": b"", "big": bytes(16385)}
        pin = self.publish(**files, movie=bytes(16386), **{".hidden": b"skip"})
        worker = self.connect("--max-file-bytes", "16385", batch_small=True)
        with patch.object(self.api, "request", wraps=self.api.request) as send:
            result = worker.once(self.api)
        [batch] = [c for c in send.call_args_list if c.args == ("POST", "small")]
        self.assertEqual(astra.decode(batch.kwargs["body"]),
                         {"commit": pin, "paths": ["work/a", "work/b", "work/é"]})
        self.assertEqual(batch.kwargs["timeout"], self.api.read_timeout)
        self.assertEqual(result["skipped"], ["movie"])
        self.assertEqual(result["downloaded"], len(files))
        self.assertEqual({p.name: p.read_bytes() for p in self.work.iterdir()}, files)
        self.assertEqual(set(worker.ledger.rows("F")), set(files))
        meter = self.api.json("meter")
        self.assertEqual((meter["small_batches"], meter["small_files"], meter["ranges"]), (1, 3, 1))
        self.assertEqual(meter["file_bytes"], sum(map(len, files.values())))
        self.assertEqual(worker.once(self.api)["downloaded"], 0)
        self.assertEqual(self.api.json("meter"), meter)
        self.publish(**files, later=b"new", movie=bytes(16386))
        self.assertEqual(worker.once(self.api)["downloaded"], 1)
        self.assertEqual((self.work / "later").read_bytes(), b"new")
        self.assertEqual(self.api.json("meter")["small_batches"], 1)

    def test_default_does_not_probe_even_if_advertised(self):
        self.publish(a=b"a")
        worker = self.connect()
        with patch.object(self.api, "read_small", side_effect=AssertionError("unexpected batch")):
            worker.once(self.api)
        self.assertEqual(self.api.json("meter")["ranges"], 1)

    def test_opt_in_with_older_gateway_keeps_ordinary_reads(self):
        self.publish(a=b"a")
        worker = self.connect(enabled=False, batch_small=True)
        with patch.object(self.api, "read_small", side_effect=AssertionError("unexpected batch")):
            worker.once(self.api)
        self.assertEqual((self.work / "a").read_bytes(), b"a")

    def test_existing_import_uses_normal_install(self):
        self.publish(a=b"a", b=b"b")
        self.work.mkdir()
        (self.work / "a").write_bytes(b"a")
        worker = self.connect("--import-existing", batch_small=True)
        with patch.object(self.api, "read_small", side_effect=AssertionError("unexpected batch")):
            worker.once(self.api)
        self.assertEqual((self.work / "b").read_bytes(), b"b")

    def test_one_bounded_batch_then_ordinary_remainder(self):
        files = {f"f{i:02}": bytes([i]) * 16384 for i in range(65)}
        self.publish(**files)
        worker = self.connect(batch_small=True)
        worker.once(self.api)
        meter = self.api.json("meter")
        self.assertEqual((meter["small_batches"], meter["small_files"], meter["ranges"]), (1, 64, 1))
        for name, data in files.items():
            self.assertTrue((self.work / name).read_bytes() == data, name)

    def test_branch_change_discards_first_batch_on_reconciliation(self):
        self.publish(note=b"old")
        worker = self.connect(batch_small=True)
        fetch = self.api.read_small

        def advance(*args):
            verified = fetch(*args)
            self.publish(note=b"new")
            return verified

        with patch.object(self.api, "read_small", advance):
            self.assertEqual(worker.once(self.api)["commit"], self.pin)
        self.assertEqual((self.work / "note").read_bytes(), b"new")
        self.assertEqual(self.api.json("meter")["small_batches"], 1)

    def test_exact_layout_refusal_only(self):
        self.publish(split=(b"a", b"b"))
        worker = self.connect(batch_small=True)
        send = self.api.request

        def mismatch(method, target, **kwargs):
            response, data = send(method, target, **kwargs)
            if target == "small":
                self.assertEqual(response.status, 422)
                response.msg.replace_header("X-Astra-Request-SHA256", "0" * 64)
            return response, data

        with patch.object(self.api, "request", mismatch), self.assertRaisesRegex(astra.Error, "refusal"):
            worker.once(self.api)
        self.assertIsNone(worker.ledger.get("binding"))
        self.assertEqual(self.api.json("meter")["ranges"], 0)
        worker.once(self.api)
        self.assertEqual((self.work / "split").read_bytes(), b"ab")
        self.assertEqual(self.api.json("meter")["ranges"], 1)

    def test_corrupt_last_item_installs_nothing_and_retry_verifies_again(self):
        self.publish(a=b"ok", b=b"bad")
        worker = self.connect(batch_small=True)
        send = self.api.request

        def damage(method, target, **kwargs):
            response, data = send(method, target, **kwargs)
            if target == "small":
                data = data[:-1] + b"!"
                response.msg.replace_header("X-Astra-SHA256", hashlib.sha256(data).hexdigest())
            return response, data

        with patch.object(self.api, "request", damage), self.assertRaisesRegex(astra.Error, "content mismatch"):
            worker.once(self.api)
        self.assertIsNone(worker.ledger.get("binding"))
        self.assertFalse(worker.ledger.rows("F"))
        self.assertEqual(list(self.work.iterdir()), [])
        self.assertEqual(worker.once(self.api)["downloaded"], 2)
        self.assertEqual(self.api.json("meter")["small_batches"], 2)

    def test_edit_during_batch_keeps_local_conflict_copy(self):
        self.publish(note=b"remote")
        worker = self.connect(batch_small=True)
        fetch = self.api.read_small

        def race(*args):
            verified = fetch(*args)
            (self.work / "note").write_bytes(b"local")
            return verified

        with patch.object(self.api, "read_small", race):
            result = worker.once(self.api)
        [conflict] = result["conflicts"]
        self.assertEqual((self.work / conflict).read_bytes(), b"local")
        self.assertEqual((self.work / "note").read_bytes(), b"remote")
        self.assertEqual(self.api.json("meter")["small_batches"], 1)
        self.assertFalse(list(self.work.glob(".astra-sync-*")))


if __name__ == "__main__":
    unittest.main()
