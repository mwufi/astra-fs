"""Offline conditional storage, plus optional native replay on fresh private peers."""

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from labs.layer_sync import apply, history, publish
from labs.layer_sync.test_publish import BASE, EDITS, EMPTY, FILES, PREFIX, REF, Storage, key, mirror, pack

if os.getenv("ASTRA_LAYER_BIN"):
    from scripts.layer_client import Layer

SIZES = {i: len(data) for i, data in FILES.items()}
NAME = "review-01"
PIN = f"{PREFIX}/pins/{NAME}"
SECOND = [(2, 1, b"AB"), (10, 0, b"123"), (10, 1, b"Z")]
THIRD = [(10, 0, b"updated"), (2, 4, b"?")]


class History(unittest.TestCase):
    def setUp(self):
        self.store = Storage()
        self.writer = mirror(self.store)
        self.first = self.writer.publish(pack(), EMPTY)
        self.store.calls.clear()

    def pin(self, **kwargs):
        return history.pin(self.writer, NAME, BASE, SIZES, **kwargs)

    def test_one_conditional_create_and_no_sync_dependency(self):
        self.assertEqual(self.pin(), self.first[0])
        self.assertEqual(self.store.objects[PIN][0], self.first[0])
        self.assertEqual(self.store.calls, [
            ("GET", REF), ("GET", key(pack())), ("PUT", PIN, {"IfNoneMatch": "*"}), ("GET", PIN),
        ])
        self.store.calls.clear()
        self.store.objects[PIN] = (b"damaged", "tag")
        second = self.writer.publish(pack(self.first, 2, SECOND), self.first)
        self.assertEqual(mirror(self.store).load(), second)
        self.assertFalse(any("/pins/" in call[1] for call in self.store.calls))

    def test_lost_ack_and_stale_name(self):
        self.store.after[PIN] = [TimeoutError()]
        self.assertEqual(self.pin(), self.first[0])
        self.assertEqual(self.pin(), self.first[0])
        second = self.writer.publish(pack(self.first, 2, SECOND), self.first)
        with self.assertRaises(publish.Conflict):
            self.pin()
        self.store.calls.clear()
        self.assertEqual(self.pin(expected=self.first[0]), self.first[0])
        with self.assertRaises(publish.Conflict):
            history.pin(self.writer, "missing", BASE, SIZES, expected=self.first[0])
        with self.assertRaises(publish.Conflict):
            history.resolve(self.writer, NAME, BASE, SIZES, expected=second[0])
        self.assertFalse(any(call[0] == "PUT" for call in self.store.calls))
        self.assertEqual(self.store.objects[REF], second)
        self.assertEqual(self.store.writes.count(PIN), 1)
        self.assertEqual(self.store.objects[PIN][0], self.first[0])

    def test_timeout_without_write_is_not_success(self):
        self.store.before[PIN] = [TimeoutError()]
        with self.assertRaises(OSError):
            self.pin()
        self.assertEqual([op[0] for op in self.store.calls].count("PUT"), 1)
        self.assertNotIn(PIN, self.store.objects)

    def test_uncertain_result_reconciles_after_another_publish(self):
        get = self.store.get_object
        self.store.after[PIN] = [TimeoutError()]

        def fail_confirmation(**request):
            if request["Key"] == PIN:
                raise TimeoutError()
            return get(**request)

        with patch.object(self.store, "get_object", side_effect=fail_confirmation):
            with self.assertRaises(OSError):
                self.pin(expected=self.first[0])
        self.writer.publish(pack(self.first, 2, SECOND), self.first)
        self.assertEqual(self.pin(expected=self.first[0]), self.first[0])
        self.assertEqual([op[1] for op in self.store.calls if op[0] == "PUT"].count(PIN), 1)

    def test_concurrent_publish_does_not_retarget_the_selected_revision(self):
        put = self.store.put_object

        def advance_before_create(**request):
            if request["Key"] == PIN:
                rival = mirror(self.store)
                rival.publish(pack(self.first, 2, SECOND), rival.load())
            return put(**request)

        with patch.object(self.store, "put_object", side_effect=advance_before_create):
            self.assertEqual(self.pin(expected=self.first[0]), self.first[0])
        self.assertNotEqual(self.store.objects[REF], self.first)
        self.assertEqual(self.store.objects[PIN][0], self.first[0])

    def test_name_and_empty_head(self):
        for name in ("", ".", "..", "a/b", "a.b", "a\\b", "-a", "a\n", "é", "a" * 65, None):
            with self.subTest(name=name), self.assertRaises(ValueError):
                history.pin(self.writer, name, BASE, SIZES)
            with self.assertRaises(ValueError):
                history.resolve(self.writer, name, BASE, SIZES)
        self.assertEqual(self.store.calls, [])
        empty = Storage()
        with self.assertRaises(FileNotFoundError):
            history.pin(mirror(empty), NAME, BASE, SIZES)
        self.assertEqual(empty.writes, [])

    def test_lookup_checks_length_before_read_and_refuses_partial_objects(self):
        for length, body in ((128 << 20, b""), (32, b"x" * 31), (32, bytes(32)), (32, b"x" * 33)):
            stream = Mock()
            stream.read.return_value = body
            obj = {"ContentLength": length, "Body": stream}
            with patch.object(self.store, "get_object", return_value=obj), self.assertRaises(ValueError):
                history.resolve(self.writer, NAME, BASE, SIZES)
            if length == 32:
                stream.read.assert_called_once_with(33)
            else:
                stream.read.assert_not_called()
            stream.close.assert_called_once()

    def test_chain_and_ranges_verified_before_naming_and_on_retrieval(self):
        self.writer.publish(pack(self.first, 2, SECOND), self.first)
        for base, sizes in ((b"!" * 32, SIZES), (BASE, {10: 1, 2: 9})):
            with self.assertRaises(ValueError):
                history.pin(self.writer, NAME, base, sizes)
        self.assertNotIn(PIN, self.store.objects)
        self.pin()
        self.store.objects[key(pack())] = (pack() + b"x", "tag")
        with self.assertRaises(ValueError):
            history.resolve(mirror(self.store), NAME, BASE, SIZES)
        with self.assertRaises(ValueError):
            history.pin(self.writer, "other", BASE, SIZES)
        self.assertNotIn(f"{PREFIX}/pins/other", self.store.objects)

    def advance(self):
        second = self.writer.publish(pack(self.first, 2, SECOND), self.first)
        self.assertEqual(self.pin(), second[0])
        third = self.writer.publish(pack(second, 3, THIRD), second)
        self.store.calls.clear()
        snapshot = history.resolve(mirror(self.store), NAME, BASE, SIZES)
        self.assertEqual(snapshot, (second[0], 2, EDITS + SECOND))
        self.assertTrue(all(call[0] == "GET" and call[1] != REF for call in self.store.calls))
        return snapshot, third

    def test_fresh_peer_does_not_need_live_head(self):
        self.advance()

    @staticmethod
    def base(root):
        (root / "base").mkdir(parents=True, mode=0o700)
        for ident, data in FILES.items():
            (root / "base" / str(ident)).write_bytes(data)

    def export_history(self, source, exporter):
        # Use the native exporter for all three objects, with a new empty store.
        self.store = Storage()
        writer = mirror(self.store)
        previous = EMPTY
        wal = source / "layer.wal"
        with Layer(os.environ["ASTRA_LAYER_BIN"], source) as local:
            self.assertEqual(local.size(2), SIZES[2])
            start = wal.stat().st_size
            for seq, edits in enumerate((EDITS, SECOND, THIRD), 1):
                apply.apply_edits(local, edits)
                end = wal.stat().st_size
                raw = subprocess.check_output(
                    [exporter, source, str(start), str(end), previous[0].hex(), str(seq)],
                    env={}, timeout=20,
                )
                self.assertEqual(raw, pack(previous, seq, edits))
                previous = writer.publish(raw, previous)
                if seq == 2:
                    history.pin(writer, NAME, BASE, SIZES, expected=previous[0])
                start = end
        return history.resolve(mirror(self.store), NAME, BASE, SIZES), previous

    @unittest.skipUnless(os.getenv("ASTRA_LAYER_BIN"), "set ASTRA_LAYER_BIN for native replay")
    def test_fresh_native_peers_recover_old_and_current_bytes_separately(self):
        binary = os.environ["ASTRA_LAYER_BIN"]
        with tempfile.TemporaryDirectory() as tmp:
            exporter = os.getenv("ASTRA_PACK_BIN")
            if exporter:
                source = Path(tmp) / "source"
                self.base(source)
                old, head = self.export_history(source, exporter)
            else:
                old, head = self.advance()
            peer = mirror(self.store)
            digest, _ = peer.load()

            def fetch(key):
                return peer.fetch(bytes.fromhex(key.removeprefix("layers/")))

            _, current = apply.verify_chain(fetch, digest, apply.ZERO, 0, BASE, SIZES)
            for name, edits in (("review", old.edits), ("current", current)):
                root = Path(tmp) / name
                self.base(root)
                with Layer(binary, root) as writer:
                    apply.apply_edits(writer, edits)
            for name, expected in (("review", {10: b"1Z3XYdgh", 2: b"1AB45678!"}),
                                   ("current", {10: b"updatedh", 2: b"1AB4?678!"})):
                with Layer(binary, Path(tmp) / name, readonly=True) as reader:
                    for ident, data in expected.items():
                        self.assertEqual(reader.read(ident, 0, len(data)), data)
        self.assertEqual(self.store.objects[REF], head)


if __name__ == "__main__":
    unittest.main()
