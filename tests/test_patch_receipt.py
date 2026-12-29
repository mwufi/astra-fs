"""Opt-in patch receipts over the real HTTP adapter, with --reference or DRIFT_BIN."""

import base64
import contextlib
import errno
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from drive_contention import FileSystem, astra, service
from bridges.cloud.origin import Native, Origin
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

    def test_metadata_reload_interrupted_after_apply_recovers_both_fields(self):
        fs, folder, ino = self.connect()
        fs.setattr(folder, mtime=-42)
        fs.write(ino, 0, b"mine")
        fs.setattr(ino, mode=0o640, mtime=-7)
        fetch = fs.remote.tree
        pins = []

        def interrupt(pin):
            pins.append(pin)
            if len(pins) == 2:
                raise astra.Interrupted("lost final metadata tree")
            return fetch(pin)

        with patch.object(fs.remote, "tree", interrupt), self.assertRaises(astra.Interrupted):
            fs.synchronize()
        content_pin, metadata_pin = pins
        attempt, = fs.journal.attempts()
        self.assertEqual(attempt.commit, content_pin)
        self.assertEqual(self.repo.snapshot(metadata_pin).commit["parents"], [content_pin])
        fs.close()
        fs, folder, ino = self.connect()
        self.assertFalse(fs.synchronize())
        self.assertEqual(fs.pin, metadata_pin)
        self.assertEqual(fs.read(ino, 0, 8), b"mineefgh")
        self.assertEqual(fs.getattr(ino)["mode"], 0o640)
        self.assertEqual(fs.getattr(ino)["mtime"], -7)
        self.assertEqual(fs.getattr(folder)["mtime"], -42)
        self.assertEqual(fs.api.json("meter")["patches"], 1)
        self.assert_pinned(fs)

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
