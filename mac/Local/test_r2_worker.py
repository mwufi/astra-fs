"""Qualification probes for the fixed-fixture socket lab, never the packaged helper.

Set DRIFT_TEST_MOTO=1, DRIFT_BIN and DRIFT_TEST_R2_WORKER (the absolute path
to a disposable worker built as in docs/benchmarks/receipt-ff9e879.md).
Run python3 -IB mac/Local/test_r2_worker.py in a fresh process. The shared-slot
and death tests characterize release blockers. They verify the observed failures
and absence of duplicate CAS. A clean test run still blocks rollout.
"""

import base64
import contextlib
import io
import os
import stat
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "tests"), str(ROOT)]
import bench_receipt_cost as lab
from bench_patch_s3 import astra, astra_auth, content_id
from reference.driftfs.repo import Repo

BIN = os.getenv("DRIFT_BIN")
WORKER = os.getenv("DRIFT_TEST_R2_WORKER")
SIZE = 8192


@unittest.skipUnless(BIN and WORKER and os.getenv("DRIFT_TEST_MOTO") == "1",
                     "requires an explicit lab worker, native CLI and loopback Moto")
class WorkerQualification(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.args = SimpleNamespace(bin=Path(BIN).resolve(strict=True),
                                   lab=Path(WORKER).resolve(strict=True), worker=False, fresh=False)
        stack = contextlib.ExitStack()
        cls.addClassCleanup(stack.close)
        tmp = stack.enter_context(tempfile.TemporaryDirectory())
        stack.enter_context(patch.dict(
            os.environ, clear=True, HOME=tmp, TMPDIR=tmp, PATH=os.defpath, NO_PROXY="127.0.0.1",
            AWS_ACCESS_KEY_ID="testing", AWS_SECRET_ACCESS_KEY="testing",
            AWS_DEFAULT_REGION="us-east-1", AWS_EC2_METADATA_DISABLED="true",
            AWS_CONFIG_FILE=os.devnull, AWS_SHARED_CREDENTIALS_FILE=os.devnull,
        ))
        import boto3

        stack.enter_context(patch.object(boto3, "DEFAULT_SESSION", None))
        cls.meter, _, _ = stack.enter_context(lab.emulator())
        cls.repo = Repo(lab.STORE, workers=1)
        cls.seed = Path(tmp) / "seed"
        cls.seed.mkdir()
        (cls.seed / "image").write_bytes(b"a" * SIZE)
        cls.repo.push("main", cls.seed)

    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.home = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.base = self.repo.push("main", self.seed, base=self.repo.head("main")[0]).id
        self.api = stack.enter_context(lab.gateway(self.home, self.args))
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(astra_auth.main([
                "add", "--auth-file", str(self.home / "users.json"), "--output-dir",
                str(self.home / "keys"), "--branch", "main", "--name", "peer",
            ]), 0)
        self.peer = stack.enter_context(contextlib.closing(
            astra.Gateway(self.api.origin, self.home / "keys/peer.token")))
        address = Path(os.environ["ASTRA_R2_SOCKET"])
        self.assertEqual(stat.S_IMODE(address.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(address.parent.stat().st_mode), 0o700)
        self.meter.take()

    def edit(self, byte, base=None, **extra):
        part = dict(offset=0, data=base64.b64encode(byte * 4096).decode("ascii"))
        return dict(branch="main", path="image", message="snapshot", base=base or self.base,
                    size=SIZE, keep=SIZE, parts=[part]) | extra

    def post(self, edit, api=None, receipt=True):
        headers = {"X-Astra-Patch-Receipt": "1"} if receipt else None
        return (api or self.api).json("patch", edit, repeat=False, timeout=15, headers=headers)

    def published(self, edit, reply=None):
        pin = self.repo.head("main")[0]
        saved = self.repo.snapshot(pin)
        row = saved.entry("image")
        data = base64.b64decode(edit["parts"][0]["data"])
        self.assertEqual(saved.commit["parents"], [edit["base"]])
        self.assertEqual(saved.commit["message"], edit["message"])
        self.assertEqual(saved.read("image"), data + b"a" * 4096)
        if reply is not None:
            content = content_id(row)
            binding = [1, "main", edit["base"], pin, edit["message"], "image", SIZE, SIZE,
                       row["mode"], row["mtime"], content, [[0, 4096, lab.digest(data)]]]
            ack = dict(v=1, mtime=row["mtime"], content_id=content,
                       binding=lab.digest(astra.encode(binding)))
            self.assertEqual(reply, dict(commit=pin, receipt=ack))
        return pin

    def ref_puts(self):
        return [e for e in self.meter.take() if e.method == "PUT" and e.key == "refs/main"]

    def stale(self, edit):
        self.meter.take()
        with self.assertRaisesRegex(astra.Conflict, "HTTP 409"):
            self.post(edit, self.peer)
        calls = self.meter.take()
        self.assertTrue(any(e.key == "refs/main" for e in calls))
        self.assertTrue(all(e.method == "GET" for e in calls))

    def test_pre_dispatch_cli_selection(self):
        cli, calls = lab.Native.run, []

        def trace(engine, *argv, **kwargs):
            with open(argv[-1], "rb") as manifest:
                calls.append(manifest.read(8))
            return cli(engine, *argv, **kwargs)

        with patch.object(lab.Native, "run", trace), lab.lab(self.home, self.args, ["live"]):
            edit = self.edit(b"1", mode=0o641, mtime=-33)
            pin = self.published(edit, self.post(edit))
            row = self.repo.snapshot(pin).entry("image")
            self.assertEqual((row["mode"], row["mtime"]), (0o641, -33))
            old = self.edit(b"2", pin)
            reply = self.post(old, receipt=False)
            self.assertEqual(reply.keys(), {"commit"})
            self.assertEqual(reply["commit"], self.published(old))
            other = self.edit(b"3", reply["commit"], message="different save")
            pin = self.published(other, self.post(other))
            live = self.edit(b"4", pin)
            pin = self.published(live, self.post(live))
            self.assertEqual(self.repo.snapshot(pin).entry("image")["mode"], 0o641)
        self.assertEqual(calls, [b"PATCH/2\n", b"PATCH/1\n", b"PATCH/1\n"])
        self.assertEqual(len(self.ref_puts()), 4)

    def test_cli_and_live_race_one_conditional_winner(self):
        with lab.lab(self.home, self.args, ["live", "cli", "live", "live"]):
            self.race(workers=1)

    def test_independent_worker_slots_race_one_conditional_winner(self):
        other = self.home / "second"
        other.mkdir(mode=0o700)
        with lab.lab(self.home, self.args, ["live"] * 2):
            one = lab.Native.run
            with lab.lab(other, self.args, ["live"] * 2):
                # Separate manifest slots and children, one scoped SDK relay.
                routes = iter([one, lab.Native.run] * 2)

                def dispatch(*args, **kwargs):
                    return next(routes)(*args, **kwargs)

                with patch.object(lab.Native, "run", dispatch):
                    self.race(workers=2)

    def race(self, workers):
        # Rendezvous after both readers acquired the same ETag. Serialize
        # conditional PUT evaluation because Moto does not make it atomic.
        ready = threading.Barrier(2, timeout=8)
        serial = threading.Lock()
        cas = lab.S3Store.cas

        def race(store, key, tag, value):
            ready.wait()
            with serial:
                return cas(store, key, tag, value)

        edits = [self.edit(b"L"), self.edit(b"R")]

        def send(index):
            try:
                return self.post(edits[index], (self.api, self.peer)[index])
            except astra.Conflict:
                return None

        children = set()
        exchange = lab.worker.exchange

        def observe(child, frame):
            children.add(child.pid)
            return exchange(child, frame)

        with (patch.object(lab.S3Store, "cas", race),
              patch.object(lab.worker, "exchange", observe), ThreadPoolExecutor(2) as pool):
            replies = list(pool.map(send, (0, 1)))
        self.assertEqual(len(children), workers)
        puts = self.ref_puts()
        self.assertEqual(sorted(e.status for e in puts), [200, 412])
        self.assertTrue(puts[0].match and puts[0].match != "*")
        self.assertEqual(puts[0].match, puts[1].match)
        winner, = [i for i, reply in enumerate(replies) if reply]
        pin = self.published(edits[winner], replies[winner])
        self.stale(edits[1 - winner])
        next_edit = self.edit(b"N", pin)
        self.published(next_edit, self.post(next_edit))

    def test_shared_slot_collision_fails_closed_before_second_frame(self):
        ready, release = threading.Event(), threading.Event()
        exchange = lab.worker.exchange

        def hold(child, frame):
            ready.set()
            if not release.wait(8):
                raise TimeoutError("first writer not released")
            return exchange(child, frame)

        edit = self.edit(b"W")
        with lab.lab(self.home, self.args, ["live", "live"]), patch.object(
            lab.worker, "exchange", side_effect=hold
        ) as rpc, ThreadPoolExecutor(1) as pool:
            first = pool.submit(self.post, edit)
            try:
                self.assertTrue(ready.wait(8))
                with self.assertRaisesRegex(astra.Interrupted, "HTTP 502"):
                    self.post(self.edit(b"B"), self.peer)
                self.assertEqual(rpc.call_count, 1)
            finally:
                release.set()
            self.published(edit, first.result(timeout=15))
        self.assertEqual(len(self.ref_puts()), 1)

    def test_dropped_child_output_has_one_publication(self):
        exchange = lab.worker.exchange

        def drop(child, frame):
            exchange(child, frame)
            raise OSError("synthetic loss after complete child reply")

        edit = self.edit(b"D")
        with lab.lab(self.home, self.args, ["live"] * 3):
            with patch.object(lab.worker, "exchange", drop), self.assertRaisesRegex(
                astra.Interrupted, "HTTP 502"
            ):
                self.post(edit)
            self.assertEqual(len(self.ref_puts()), 1)
            pin = self.published(edit)
            self.stale(edit)
            later = self.edit(b"E", pin)
            self.published(later, self.post(later))

    def death(self, after):
        exchange, cas = lab.worker.exchange, lab.S3Store.cas
        workers, pipe_errors = [], []

        def kill():
            workers[0].kill()
            workers[0].wait(timeout=5)

        def send(child, frame):
            workers.append(child)
            if not after and len(workers) == 1:
                kill()
            try:
                return exchange(child, frame)
            except BrokenPipeError:
                pipe_errors.append(child)
                raise

        def commit(store, key, tag, value):
            result = cas(store, key, tag, value)
            # The child is blocked waiting for the socket CAS acknowledgment.
            if after:
                kill()
            return result

        edit = self.edit(b"K")
        # A broken pipe to the child reaches the HTTP disconnect handler.
        # EOF while waiting for a reply instead takes the storage error path.
        disconnect = "gateway connection failed"
        # Existing worker.child also reports the nonzero exit during shutdown.
        with self.assertRaisesRegex(RuntimeError, "child failed"), lab.lab(
            self.home, self.args, ["live", "live"]
        ), patch.object(lab.worker, "exchange", send), patch.object(lab.S3Store, "cas", commit):
            with self.assertRaisesRegex(astra.Interrupted, "HTTP 502" if after else disconnect):
                self.post(edit)
            events = self.meter.take()
            puts = [e for e in events if e.method == "PUT"]
            if after:
                self.assertEqual([e.status for e in puts if e.key == "refs/main"], [200])
                self.assertTrue(puts[-1].match and puts[-1].match != "*")
            else:
                self.assertEqual(puts, [])
            pin = self.published(edit) if after else self.base
            self.assertEqual(self.repo.head("main")[0], pin)
            later = self.edit(b"M", pin)
            with self.assertRaisesRegex(astra.Interrupted, disconnect):
                self.post(later)
            self.assertEqual(workers, [workers[0]] * 2)
            self.assertEqual(pipe_errors, [workers[0]] * (1 if after else 2))
            self.assertFalse(self.ref_puts())
        # Explicit recovery outside the failed worker, using the observed head.
        self.published(later, self.post(later, self.peer))

    def test_worker_death_before_request(self):
        self.death(False)

    def test_worker_death_after_cas_before_ack(self):
        self.death(True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
