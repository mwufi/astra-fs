"""Opt-in patch receipts over the real HTTP adapter, with --reference or DRIFT_BIN."""

import base64
import contextlib
import errno
import json
import os
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from drive_contention import FileSystem, astra, service
from bridges.cloud.origin import Native, Origin
from reference.driftfs.cache import Corrupt
from reference.driftfs.layout import FRAME, Packer
from reference.driftfs.repo import Repo


class PatchReceipt(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.home = Path(self.stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.repo = Repo(self.home / "objects")
        seed = self.home / "seed"
        (seed / "folder").mkdir(parents=True)
        (seed / "folder/file").write_bytes(b"abcdefgh")
        self.base = self.repo.push("main", seed).id
        self.url = self.stack.enter_context(service(self.home, [], os.getenv("DRIFT_BIN")))

    def connect(self):
        api = astra.Gateway(self.url, self.home / "keys/agent.token")
        self.stack.callback(api.close)
        fs = FileSystem(api, "main", self.home / "journal", delay=0)
        self.stack.callback(fs.close)
        folder = fs.lookup(1, "folder")
        return fs, folder, fs.lookup(folder, "file")

    def assert_pinned(self, fs):
        tree = fs.api.tree(fs.pin)
        self.assertEqual(fs.entries, {row["path"]: row for row in tree["entries"]})
        self.assertEqual(list(fs.journal.attempts()), [])

    def test_ten_thousand_files_dirty_move_and_local_directory_cookie(self):
        entries = self.repo.snapshot(self.base).entries
        for i in range(9999):
            entries[f"peer-{i:04}"] = entries["folder/file"]
        self.repo.publish("main", self.base, entries, {})
        fs, folder, ino = self.connect()
        fs.write(ino, 0, b"Z")
        fs.write(ino, 7, b"X")
        fs.rename(folder, "file", folder, "film-π")
        fs.setattr(folder, mtime=-42)
        fs.create(folder, ".DS_Store", 0o600)
        cookie = fs.getattr(folder)["mtime"]
        self.assertNotEqual(cookie, -42)
        self.assertEqual(fs.entries["folder"]["mtime"], -42)
        unrelated = fs.nodes[fs.lookup(1, "peer-9998")]
        before = fs.publications
        read_receipt = Origin.patch_receipt
        reads = []

        def measure(origin, spec, commit, native):
            with patch.object(origin.repo.io, "get", wraps=origin.repo.io.get) as get:
                reply = read_receipt(origin, spec, commit, native)
                kinds = [call.args[0].partition("/")[0] for call in get.call_args_list]
                reads.append((native is not None, kinds))
                return reply

        with (
            patch.object(Origin, "tree", side_effect=AssertionError("full tree")),
            patch.object(Origin, "patch_receipt", measure),
            patch.object(fs, "_index", side_effect=AssertionError("rebuilt inode map")),
        ):
            self.assertTrue(fs.synchronize())
            # A second byte-identical overwrite may reuse the same content ID.
            content = fs.entries["folder/film-π"]["content_id"]
            fs.write(ino, 0, b"Z")
            self.assertTrue(fs.synchronize())
            self.assertEqual(fs.entries["folder/film-π"]["content_id"], content)
        self.assertIn(reads, ([(True, [])] * 2, [(False, ["commits", "pages"])] * 2))
        self.assertEqual(fs.publications, before + 2)
        self.assertEqual(fs.getattr(folder)["mtime"], cookie)
        self.assertIs(fs.nodes[unrelated.ino], unrelated)
        self.assertEqual(fs.lookup(folder, "film-π"), ino)
        self.assertEqual(fs.read(ino, 0, 8), b"ZbcdefgX")
        self.assert_pinned(fs)

    def test_old_gateway_or_proxy_ignoring_header_uses_pinned_tree(self):
        fs, _, ino = self.connect()
        request = fs.remote.request

        def legacy(method, target, **kwargs):
            if target == "patch":
                self.assertEqual(kwargs["headers"].pop("X-Astra-Patch-Receipt"), "1")
            response, data = request(method, target, **kwargs)
            if target == "patch":
                self.assertEqual(astra.decode(data).keys(), {"commit"})
            return response, data

        fs.write(ino, 2, b"ok")
        with (
            patch.object(fs.remote, "request", legacy),
            patch.object(fs.remote, "tree", wraps=fs.remote.tree) as tree,
        ):
            self.assertTrue(fs.synchronize())
        tree.assert_called_once_with(fs.pin)
        self.assertEqual(fs.read(ino, 0, 8), b"abokefgh")
        self.assert_pinned(fs)

    def test_newer_dirty_generation_rebases_on_receipt_without_refetch(self):
        fs, _, ino = self.connect()
        publish = fs._publish

        def newer(frozen, base):
            result = publish(frozen, base)
            fs.write(ino, 4, b"next")
            return result

        fs.write(ino, 0, b"mine")
        with (
            patch.object(fs, "_publish", newer),
            patch.object(fs.remote, "tree", side_effect=AssertionError("refetched tree")),
        ):
            self.assertTrue(fs.synchronize())
        self.assertEqual(fs.status()["pending"], 1)
        self.assertEqual(self.repo.snapshot(fs.pin).read("folder/file"), b"mineefgh")
        self.assertEqual(fs.read(ino, 0, 8), b"minenext")
        self.assertTrue(fs.synchronize())
        self.assertEqual(self.repo.snapshot(fs.pin).read("folder/file"), b"minenext")
        self.assert_pinned(fs)

    def test_lost_legacy_tree_fetch_keeps_the_acknowledged_pin_for_recovery(self):
        fs, _, ino = self.connect()
        send = fs.remote.json

        def legacy(route, *args, **kwargs):
            if route == "patch":
                kwargs.pop("headers", None)
            return send(route, *args, **kwargs)

        fs.write(ino, 0, b"mine")
        with (
            patch.object(fs.remote, "json", legacy),
            patch.object(fs.remote, "tree", side_effect=astra.Interrupted("offline")),
            self.assertRaises(astra.Interrupted),
        ):
            fs.synchronize()
        pin = self.repo.head("main")[0]
        attempt, = fs.journal.attempts()
        self.assertEqual(attempt.commit, pin)
        fs.close()
        fs, _, ino = self.connect()
        self.assertEqual(fs.pin, pin)
        self.assertEqual(fs.read(ino, 0, 8), b"mineefgh")
        self.assertFalse(fs.synchronize())
        self.assertEqual(fs.api.json("meter")["patches"], 1)
        self.assert_pinned(fs)

    def test_commit_only_reply_echoing_base_cannot_retire_dirty_bytes(self):
        fs, _, ino = self.connect()
        send = fs.remote.json

        def stale(route, *args, **kwargs):
            if route == "patch":
                return {"commit": self.base}
            return send(route, *args, **kwargs)

        fs.write(ino, 0, b"mine")
        with patch.object(fs.remote, "json", stale), self.assertRaises(astra.Error):
            fs.synchronize()
        self.assertEqual(fs.pin, self.base)
        self.assertEqual(fs.status()["pending"], 1)
        fs.close()
        fs, _, ino = self.connect()
        self.assertEqual(fs.read(ino, 0, 8), b"mineefgh")
        self.assertTrue(fs.synchronize())
        self.assertEqual(self.repo.snapshot(fs.pin).read("folder/file"), b"mineefgh")
        self.assert_pinned(fs)

    def test_lost_metadata_tree_after_commit_only_reply_recovers_both_fields(self):
        fs, folder, ino = self.connect()
        fs.setattr(folder, mtime=-42)
        base = fs.pin
        fs.write(ino, 0, b"mine")
        fs.setattr(ino, mode=0o640, mtime=-7)
        send = fs.remote.json

        def without_header(route, *args, **kwargs):
            if route == "patch":
                kwargs.pop("headers")
            return send(route, *args, **kwargs)

        with (
            patch.object(fs.remote, "json", without_header),
            patch.object(fs.remote, "tree", side_effect=astra.Interrupted("lost tree")),
            self.assertRaises(astra.Interrupted),
        ):
            fs.synchronize()
        saved = self.repo.snapshot("main")
        attempt, = fs.journal.attempts()
        self.assertEqual(attempt.commit, saved.id)
        self.assertTrue(attempt.atomic_metadata)
        self.assertEqual(saved.commit["parents"], [base])
        self.assertEqual(saved.entry("folder/file")["mode"], 0o640)
        self.assertEqual(saved.entry("folder/file")["mtime"], -7)
        fs.close()
        fs, folder, ino = self.connect()
        self.assertFalse(fs.synchronize())
        self.assertEqual(fs.pin, saved.id)
        self.assertEqual(fs.read(ino, 0, 8), b"mineefgh")
        self.assertEqual(fs.getattr(ino)["mode"], 0o640)
        self.assertEqual(fs.getattr(ino)["mtime"], -7)
        self.assertEqual(fs.getattr(folder)["mtime"], -42)
        self.assertEqual(fs.api.json("meter")["patches"], 1)
        self.assert_pinned(fs)

    def test_lost_sparse_ack_preserves_earlier_and_later_peer_permissions(self):
        size, chunk = 2 << 30, 16 << 20
        packer = Packer({}, self.repo.io.put)
        loc = packer.add(b"a" * chunk)
        packer.flush()
        entries = self.repo.snapshot(self.base).entries
        entries["folder/file"] = dict(kind="file", size=size, mode=0o644, mtime=1,
                                      chunks=[loc] * (size // chunk))
        self.repo.publish("main", self.base, entries, {})
        fs, _, ino = self.connect()
        fs.write(ino, size - 1, b"Z")
        fs.setattr(ino, mtime=0)

        def peer(base, mode, ns):
            return fs.api.json("apply", {
                "branch": "main", "base": base, "message": "peer",
                "ops": [{"op": "chmod", "path": "folder/file", "mode": mode},
                        {"op": "timestamp", "path": "folder/file", "mtime": ns}],
            })["commit"]

        base = peer(fs.pin, 0o600, -1)
        send = fs.remote.json
        replies = []

        def intercept(route, *args, **kwargs):
            if route != "patch":
                return send(route, *args, **kwargs)
            if not replies:
                replies.append(None)
                raise astra.Error("gateway returned HTTP 413")
            reply = send(route, *args, **kwargs)
            saved = self.repo.snapshot(reply["commit"])
            self.assertEqual(saved.commit["parents"], [base])
            self.assertEqual(saved.entry("folder/file")["mode"], 0o600)
            self.assertEqual(saved.entry("folder/file")["mtime"], 0)
            self.assertEqual(saved.read("folder/file", size - 2, 2), b"aZ")
            replies.append(peer(saved.id, 0o400, 15))
            raise astra.Interrupted("lost response")

        with (
            patch.object(fs.remote, "json", intercept),
            patch.object(astra, "transfer", side_effect=AssertionError("full upload")),
            patch.object(fs.upload_pages, "part", side_effect=AssertionError("unexpected read")),
        ):
            with self.assertRaisesRegex(astra.Error, "413"):
                fs.synchronize()
            self.assertEqual(fs.status()["pending"], 1)
            self.assertEqual(fs.api.head("main"), base)
            with self.assertRaises(astra.Interrupted):
                fs.synchronize()
        fs.close()
        fs, _, ino = self.connect()
        self.assertFalse(fs.synchronize())
        self.assertEqual(fs.pin, replies[1])
        self.assertEqual(fs.getattr(ino)["mode"], 0o400)
        self.assertEqual(fs.getattr(ino)["mtime"], 15)
        self.assertEqual(fs.status()["pending"], 0)
        self.assertLessEqual(fs.status()["received"], FRAME)
        meter = fs.api.json("meter")
        self.assertEqual((meter["patches"], meter["upload_bytes"]), (1, 1))
        self.assertEqual((meter["patch_read_bytes"], meter["patch_write_bytes"]), (FRAME, FRAME))
        self.assert_pinned(fs)

    def test_valid_binding_over_a_different_timestamp_cannot_retire_the_edit(self):
        fs, _, ino = self.connect()
        fs.write(ino, 0, b"X")
        fs.setattr(ino, mode=0o600, mtime=0)
        send = fs.remote.json

        def substitute(route, *args, **kwargs):
            if route == "patch":
                return send(route, dict(args[0], mtime=-1), **kwargs)
            return send(route, *args, **kwargs)

        with patch.object(fs.remote, "json", substitute):
            for _ in range(2):
                with self.assertRaisesRegex(astra.Error, "metadata"):
                    fs.synchronize()
                self.assertEqual(fs.status()["pending"], 1)
                self.assertEqual(fs.pin, self.base)
        self.assertEqual(fs.api.json("meter")["patches"], 1)

    def test_a_later_byte_edit_does_not_replay_an_acknowledged_chmod(self):
        fs, _, ino = self.connect()
        for i, (lost, newer_mode) in enumerate(((False, None), (True, None), (True, 0o700))):
            with self.subTest(lost=lost, newer_mode=newer_mode):
                fs.write(ino, 0, bytes([i]))
                fs.setattr(ino, mode=0o755)
                send = fs.remote.json

                def concurrent(route, *args, **kwargs):
                    reply = send(route, *args, **kwargs)
                    if route == "patch":
                        fs.write(ino, 1, bytes([i + 1]))
                        if newer_mode is not None:
                            fs.setattr(ino, mode=newer_mode)
                        fs.api.json("apply", {
                            "branch": "main", "base": reply["commit"], "message": "peer",
                            "ops": [{"op": "chmod", "path": "folder/file", "mode": 0o600}],
                        })
                        if lost:
                            raise astra.Interrupted("lost patch response")
                    return reply

                with patch.object(fs.remote, "json", concurrent):
                    if lost:
                        with self.assertRaises(astra.Interrupted):
                            fs.synchronize()
                    else:
                        self.assertTrue(fs.synchronize())
                if lost:
                    fs.close()
                    fs, _, ino = self.connect()
                self.assertEqual(fs.status()["pending"], 1)
                self.assertTrue(fs.synchronize())
                saved = self.repo.snapshot("main")
                self.assertEqual(saved.entry("folder/file")["mode"], newer_mode or 0o600)
                self.assertEqual(saved.read("folder/file")[:2], bytes([i, i + 1]))
                self.assert_pinned(fs)

    def test_gateway_checks_expected_metadata_against_writer_receipt(self):
        fs, _, ino = self.connect()
        fs.write(ino, 0, b"X")
        fs.setattr(ino, mode=0o755, mtime=0)
        receive = Origin.patch_receipt

        def validate(origin, spec, commit, native):
            for fields in ({"mode": 0o600}, {"mtime": 123}):
                with self.assertRaisesRegex(Corrupt, "requested metadata"):
                    receive(origin, replace(spec, **fields), commit, native)
            return receive(origin, spec, commit, native)

        with (
            patch.object(Origin, "patch_receipt", validate),
            patch.object(fs.remote, "tree", side_effect=AssertionError("full tree")),
        ):
            self.assertTrue(fs.synchronize())
        self.assertEqual(fs.entries["folder/file"]["mode"], 0o755)
        self.assertEqual(fs.entries["folder/file"]["mtime"], 0)
        self.assert_pinned(fs)
        request = dict(branch="main", base=fs.pin, path="folder/file", size=8, keep=8,
                       message="invalid metadata", parts=[{"offset": 0, "data": "WA=="}])
        for bad in ({"mode": False}, {"mode": 0o1000}, {"mode": None}, {"mode": -1},
                    {"mtime": 0}, {"mode": 0, "mtime": False}, {"mode": 0, "mtime": None},
                    {"mode": 0, "mtime": 1 << 63}, {"mode": 0, "mtime": -(1 << 63) - 1}):
            with self.subTest(bad=bad), self.assertRaisesRegex(astra.Error, "HTTP 400"):
                fs.api.json("patch", request | bad)
        self.assertEqual(fs.api.head("main"), fs.pin)

    def test_reply_stays_pinned_if_peer_replaces_file_before_receipt(self):
        fs, _, ino = self.connect()
        read_receipt = Origin.patch_receipt
        peer = self.home / "peer"
        peer.write_bytes(b"new peer")

        def advance(origin, spec, commit, native):
            self.repo.replace("main", spec.path, peer, commit)
            return read_receipt(origin, spec, commit, native)

        fs.write(ino, 0, b"mine")
        with patch.object(Origin, "patch_receipt", advance):
            self.assertTrue(fs.synchronize())
        self.assertNotEqual(fs.pin, self.repo.head("main")[0])
        self.assertEqual(fs.read(ino, 0, 8), b"mineefgh")
        self.assert_pinned(fs)
        self.assertFalse(fs.synchronize())
        with self.assertRaises(OSError) as error:
            fs.write(ino, 0, b"late")
        self.assertEqual(error.exception.errno, errno.ESTALE)
        self.assertEqual(fs.read(fs.paths["folder/file"], 0, 8), b"new peer")

    def test_stale_mutable_head_does_not_bypass_cas(self):
        fs, _, ino = self.connect()
        peer = self.home / "peer"
        peer.write_bytes(b"new peer")
        tip = self.repo.replace("main", "folder/file", peer, self.base).id
        fs.write(ino, 0, b"mine")
        with patch.object(fs.remote, "head", return_value=self.base), self.assertRaises(astra.Conflict):
            fs.synchronize()
        self.assertEqual(self.repo.head("main")[0], tip)
        fs.refresh()
        self.assertEqual(fs.status()["conflicts"], 1)
        self.assertEqual(fs.read(ino, 0, 8), b"mineefgh")
        self.assertEqual(fs.read(fs.paths["folder/file"], 0, 8), b"new peer")

    def test_bad_receipt_leaves_pre_cas_evidence_and_recovers_without_resending(self):
        fs, _, ino = self.connect()
        send = fs.remote.json
        faults = ({"v": True}, {"mtime": False}, {"mtime": 1 << 63},
                  {"content_id": "0" * 64}, {"binding": "f" * 64})
        for i, fault in enumerate(faults):
            with self.subTest(fault=fault):
                def corrupt(route, *args, **kwargs):
                    reply = send(route, *args, **kwargs)
                    if route == "patch":
                        reply["receipt"].update(fault)
                    return reply

                before = fs.pin
                fs.write(ino, 0, bytes([i]))
                with patch.object(fs.remote, "json", corrupt), self.assertRaises(astra.Error):
                    fs.synchronize()
                self.assertEqual(fs.pin, before)
                self.assertEqual(fs.status()["pending"], 1)
                attempt, = fs.journal.attempts()
                self.assertIsNone(attempt.commit)
                self.assertFalse(fs.synchronize())
                self.assert_pinned(fs)
                self.assertEqual(fs.read(ino, 0, 1), bytes([i]))
        self.assertEqual(fs.api.json("meter")["patches"], len(faults))

    def test_same_marker_and_different_payload_cannot_acknowledge_a_save(self):
        fs, _, ino = self.connect()
        send = fs.remote.json

        def substitute(route, *args, **kwargs):
            if route == "patch":
                part = {"offset": 0, "data": base64.b64encode(b"peer").decode()}
                return send(route, dict(args[0], parts=[part]), **kwargs)
            return send(route, *args, **kwargs)

        fs.write(ino, 0, b"mine")
        with patch.object(fs.remote, "json", substitute), self.assertRaises(astra.Error):
            fs.synchronize()
        fs.refresh()
        self.assertEqual(fs.status()["conflicts"], 1)
        self.assertEqual(fs.read(ino, 0, 8), b"mineefgh")
        self.assertEqual(fs.read(fs.paths["folder/file"], 0, 8), b"peerefgh")

    @unittest.skipUnless(os.getenv("DRIFT_BIN"), "set DRIFT_BIN to the native executable")
    def test_legacy_native_report_uses_pinned_reads(self):
        fs, _, ino = self.connect()
        run = Native.run

        def legacy(engine, *args, **kwargs):
            if args[0] == "patch":
                kwargs["receipt"] = False
            return run(engine, *args, **kwargs)

        fs.write(ino, 0, b"mine")
        with patch.object(Native, "run", legacy), patch.object(
            Origin, "patch_receipt", autospec=True, side_effect=Origin.patch_receipt
        ) as receipt:
            self.assertTrue(fs.synchronize())
        self.assertIsNone(receipt.call_args.args[-1])
        self.assert_pinned(fs)

    @unittest.skipUnless(os.getenv("DRIFT_BIN"), "set DRIFT_BIN to the native executable")
    def test_corrupt_native_result_after_cas_recovers_without_replay(self):
        fs, _, ino = self.connect()
        run = Native.run
        writes = []

        def corrupt(engine, *args, **kwargs):
            raw = run(engine, *args, **kwargs)
            if args[0] != "patch":
                return raw
            reply = json.loads(raw)
            writes.append(reply)
            if fault == "stale":
                # A complete earlier report whose commit differs from this base.
                return astra.encode(writes[0])
            if fault == "duplicate":
                return b'{"report":null,' + raw[1:]
            if fault == "null":
                reply["receipt"] = None
            else:
                reply["receipt"].update(fault)
            return astra.encode(reply)

        faults = ("duplicate", "null", "stale", {"v": True}, {"mode": False}, {"mode": 512},
                  {"mtime": 1 << 63}, {"content_id": "A" * 64}, {"binding": "0" * 64},
                  {"mode": 0o755}, {"extra": 0})
        with patch.object(Native, "run", corrupt):
            for i, fault in enumerate(faults):
                with self.subTest(fault=fault):
                    before = fs.pin
                    fs.write(ino, 0, bytes([i]))
                    with self.assertRaisesRegex(astra.Interrupted, "HTTP 502"):
                        fs.synchronize()
                    self.assertEqual(fs.pin, before)
                    self.assertEqual(fs.status()["pending"], 1)
                    self.assertFalse(fs.synchronize())
                    self.assertEqual(len(writes), i + 1)
                    self.assertEqual(fs.pin, writes[-1]["report"]["commit"])
                    self.assertEqual(self.repo.snapshot(fs.pin).commit["parents"], [before])
                    self.assert_pinned(fs)

    def test_failed_receipt_read_after_publication_reopens_without_replay(self):
        fs, _, ino = self.connect()
        fs.write(ino, 0, b"mine")
        with patch.object(Origin, "patch_receipt", side_effect=OSError()), self.assertRaises(astra.Interrupted):
            fs.synchronize()
        fs.close()
        fs, _, ino = self.connect()
        self.assertFalse(fs.synchronize())
        self.assertEqual(fs.api.json("meter")["patches"], 1)
        self.assertEqual(fs.read(ino, 0, 8), b"mineefgh")
        self.assert_pinned(fs)


if __name__ == "__main__":
    unittest.main(verbosity=2)
