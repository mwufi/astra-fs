"""Synthetic replay checks with ASTRA_LAYER_BIN and ASTRA_PACK_BIN."""

import errno
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from labs.layer_sync import apply, publish, safe_replay
from labs.layer_sync.test_publish import BASE, EDITS, EMPTY, FILES, REF, Storage, key, mirror, pack
from scripts.layer_client import Layer

LAYER = os.getenv("ASTRA_LAYER_BIN")
PACK = os.getenv("ASTRA_PACK_BIN")
SIZES = {i: len(data) for i, data in FILES.items()}
SECOND = [(2, 1, b"AB"), (10, 0, b"123"), (10, 1, b"Z")]
FIRST_BYTES = {2: b"12345678!", 10: b"abaXYdgh"}
SECOND_BYTES = {2: b"1AB45678!", 10: b"1Z3XYdgh"}


@unittest.skipUnless(LAYER and PACK, "set ASTRA_LAYER_BIN and ASTRA_PACK_BIN")
class Replay(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.wal = self.root / "layer.wal"
        (self.root / "base").mkdir()
        for fid, data in FILES.items():
            (self.root / "base" / str(fid)).write_bytes(data)
        self.store = Storage()
        self.sender, self.peer = mirror(self.store), mirror(self.store)
        self.first = self.sender.publish(pack(), EMPTY)

    def advance(self):
        return self.sender.publish(pack(self.first, 2, SECOND), self.first)

    def receive(self, previous=None, binary=LAYER, **kw):
        return safe_replay.receive(self.peer, binary, PACK, self.root, BASE, SIZES, previous, **kw)

    def check_bytes(self, expected):
        with Layer(LAYER, self.root, readonly=True) as reader:
            for fid, data in expected.items():
                self.assertEqual(reader.read(fid, 0, len(data)), data)

    def cache(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        # The native exporter declines to save a record in the base's clock tick.
        time.sleep(0.02)
        return Path(directory.name).resolve()

    def test_optional_cache_hit_and_replay_keep_wal_checks(self):
        cache = self.cache()
        record = cache / "apack-base-v1"
        first = self.receive(fingerprint_cache=cache)
        initial = record.stat()
        self.assertEqual(record.read_bytes()[40:72], BASE)
        before = self.wal.read_bytes()
        self.store.calls.clear()
        self.assertEqual(self.receive(first, fingerprint_cache=cache), first)
        self.assertEqual(self.store.calls, [("GET", REF)])
        self.assertEqual(self.wal.read_bytes(), before)
        head = self.advance()
        second = self.receive(first, expected=head[0], fingerprint_cache=cache)
        self.check_bytes(SECOND_BYTES)
        self.assertEqual(second.digest, head[0])
        self.assertEqual((record.stat().st_ino, record.stat().st_ctime_ns),
                         (initial.st_ino, initial.st_ctime_ns))
        with self.assertRaises(publish.Conflict):
            self.receive(first, fingerprint_cache=cache)

    def test_cached_current_receipt_checks_untouched_file_even_with_restored_mtime(self):
        # The WAL never mentions file 2. Only the base inventory can catch this.
        self.peer = mirror(Storage())
        self.peer.publish(pack(edits=[(10, 0, b"X")]), EMPTY)
        cache = self.cache()
        receipt = self.receive(fingerprint_cache=cache)
        self.assertTrue((cache / "apack-base-v1").is_file())
        before = self.wal.read_bytes()
        target = self.root / "base/2"
        st = target.stat()
        target.write_bytes(b"X23456789")
        os.utime(target, ns=(st.st_atime_ns, st.st_mtime_ns))
        with self.assertRaises(publish.Conflict):
            self.receive(receipt, fingerprint_cache=cache)
        self.assertEqual(self.wal.read_bytes(), before)

    def test_cached_hit_cannot_bind_replacement_after_preflight(self):
        cache = self.cache()
        self.peer = mirror(Storage())
        receipt = self.receive(fingerprint_cache=cache)
        self.peer.publish(pack(), EMPTY)
        record = cache / "apack-base-v1"
        inode = record.stat().st_ino
        real = subprocess.check_output

        def replace(*args, **kwargs):
            digest = real(*args, **kwargs)
            self.assertEqual(record.stat().st_ino, inode)
            target = self.root / "base/2"
            replacement = self.root / "replacement"
            replacement.write_bytes(FILES[2])
            replacement.replace(target)
            return digest

        with patch.object(subprocess, "check_output", replace), self.assertRaises(OSError):
            self.receive(receipt, fingerprint_cache=cache)
        self.assertEqual(self.wal.read_bytes(), b"ALOG/02\n" + bytes(32))

    def test_unsafe_cache_fails_closed_and_default_never_uses_it(self):
        cache = self.cache()
        record = cache / "apack-base-v1"
        first = self.receive(fingerprint_cache=cache)
        before = self.wal.read_bytes()
        record.write_bytes(b"damaged")
        self.assertEqual(self.receive(first), first)
        self.assertEqual(record.read_bytes(), b"damaged")
        self.assertEqual(self.receive(first, fingerprint_cache=cache), first)
        self.assertEqual(record.read_bytes()[40:72], BASE)
        self.advance()
        record.chmod(0o644)
        with self.assertRaises(subprocess.CalledProcessError):
            self.receive(first, fingerprint_cache=cache)
        for path in ("", self.root, self.root / "base"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.receive(first, fingerprint_cache=path)
        self.assertEqual(self.wal.read_bytes(), before)

    def test_multiple_packs_one_durable_batch_then_exact_retry(self):
        head = self.advance()
        receipt = self.receive(expected=head[0])
        self.assertEqual((receipt.digest, receipt.sequence, receipt.base), (head[0], 2, BASE))
        raw = self.wal.read_bytes()
        self.assertEqual(raw[:40], b"ALOG/02\n" + receipt.seal)
        self.assertEqual(raw.count(b"BATCH/1\n"), 1)
        self.assertEqual(int.from_bytes(raw[64:72], "little"), len(EDITS + SECOND))
        self.check_bytes(SECOND_BYTES)
        self.store.calls.clear()
        self.assertEqual(self.receive(receipt), receipt)
        self.assertEqual(self.store.calls, [("GET", REF)])
        self.assertEqual(self.wal.read_bytes(), raw)
        for fid, data in FILES.items():
            self.assertEqual((self.root / "base" / str(fid)).read_bytes(), data)

    def test_verified_suffix_must_fit_remaining_native_capacity(self):
        receipt = self.receive()
        self.assertEqual(receipt.records, len(EDITS))
        self.advance()
        before = self.wal.read_bytes()
        end = len(before) + 96 + sum(48 + len(data) for _, _, data in SECOND)
        for attr, limit in (("MAX_BYTES", end - 1), ("MAX_EDITS", len(EDITS + SECOND) - 1)):
            with self.subTest(attr=attr), patch.object(apply, attr, limit), patch.object(Layer, "write") as write:
                with self.assertRaises(OSError) as error:
                    self.receive(receipt)
                self.assertEqual(error.exception.errno, errno.ENOSPC)
                write.assert_not_called()
                self.assertEqual(self.wal.read_bytes(), before)
        with patch.object(apply, "MAX_BYTES", end), patch.object(apply, "MAX_EDITS", len(EDITS + SECOND)):
            self.assertEqual(self.receive(receipt).records, len(EDITS + SECOND))
            self.assertEqual(self.wal.stat().st_size, end)

    def test_wrong_head_or_damaged_ancestor_fails_before_local_writes(self):
        self.advance()
        with self.assertRaises(publish.Conflict):
            self.receive(expected=self.first[0])
        self.store.objects[key(pack())] = (pack() + b"!", "wrong")
        with self.assertRaises(ValueError):
            self.receive()
        self.assertFalse(self.wal.exists())

    def test_changed_base_same_lengths(self):
        (self.root / "base/2").write_bytes(b"X23456789")
        with self.assertRaises(publish.Conflict):
            self.receive()
        self.assertEqual(self.wal.read_bytes(), b"ALOG/02\n" + bytes(32))

    def test_change_after_fingerprint_aborts_even_after_another_staged_edit(self):
        target = self.root / "base/2"
        fingerprint = subprocess.check_output

        def change_after_hash(*args, **kwargs):
            result = fingerprint(*args, **kwargs)
            target.write_bytes(b"X23456789")
            return result

        with patch.object(subprocess, "check_output", change_after_hash):
            with self.assertRaises(OSError) as fault:
                self.receive()
        self.assertEqual(fault.exception.errno, errno.EIO)
        self.assertEqual(self.wal.read_bytes(), b"ALOG/02\n" + bytes(32))
        target.write_bytes(FILES[2])
        self.assertEqual(self.receive().digest, self.first[0])
        self.check_bytes(FIRST_BYTES)

    def test_marker_rejects_identical_replacement_then_original_can_catch_up(self):
        warm = self.cache()
        receipt = self.receive(fingerprint_cache=warm)
        self.assertTrue((warm / "apack-base-v1").is_file())
        marker = self.root / "layer.init"
        init = marker.read_bytes()
        self.assertEqual(init[:8], b"INIT/01\n")
        head = self.advance()
        saved = self.wal.rename(self.root / "original")
        self.wal.write_bytes(saved.read_bytes())
        for cache in (None, warm):
            with self.subTest(cache=cache), self.assertRaises(OSError):
                self.receive(receipt, fingerprint_cache=cache)
        self.assertEqual(self.wal.read_bytes(), saved.read_bytes())
        self.assertEqual(marker.read_bytes(), init)
        saved.replace(self.wal)
        current = self.receive(receipt, expected=head[0])
        self.assertEqual((current.digest, current.sequence), (head[0], 2))
        self.assertEqual(marker.read_bytes(), init)
        self.check_bytes(SECOND_BYTES)

    def test_offline_edit_during_fetch_and_retry_with_old_receipt(self):
        receipt = self.receive()
        self.advance()
        fetch = self.peer.fetch

        def racing_fetch(digest):
            with Layer(LAYER, self.root) as other:
                other.write(2, 3, b"local")
            return fetch(digest)

        with patch.object(self.peer, "fetch", racing_fetch), self.assertRaises(publish.Conflict):
            self.receive(receipt)
        before = self.wal.read_bytes()
        for previous in (receipt, None):
            with self.assertRaises(publish.Conflict):
                self.receive(previous)
        self.assertEqual(self.wal.read_bytes(), before)
        self.check_bytes({2: b"123local!", 10: FIRST_BYTES[10]})

    def test_concurrent_native_writer_owns_lock(self):
        receipt = self.receive()
        self.advance()
        before = self.wal.read_bytes()
        with Layer(LAYER, self.root) as other:
            other.write(2, 0, b"L")
            with self.assertRaises(OSError):
                self.receive(receipt)
            self.assertEqual(self.wal.read_bytes(), before)
            self.check_bytes(FIRST_BYTES)
        self.check_bytes({2: b"L2345678!", 10: FIRST_BYTES[10]})

    def test_rollback_or_lost_local_log(self):
        receipt = self.receive()
        first = self.wal.read_bytes()
        self.advance()
        newer = self.receive(receipt)
        self.check_bytes(SECOND_BYTES)
        self.store.objects[REF] = self.first
        with self.assertRaises(ValueError):
            self.receive(newer)
        self.store.objects[REF] = (newer.digest, "current")
        self.wal.write_bytes(first)
        with self.assertRaises(publish.Conflict):
            self.receive(newer)
        self.wal.unlink()
        with self.assertRaises(FileNotFoundError):
            self.receive(newer)
        self.assertFalse(self.wal.exists())

    def test_interruption_during_sync_or_lost_ack_never_replays_a_prefix(self):
        receipt = self.receive()
        self.advance()
        before = self.wal.read_bytes()
        sync = Layer.sync
        for committed in (False, True):
            def fault(client):
                if self.wal.stat().st_size == len(before) and client.read(2, 1, 2) == b"AB":
                    if committed:
                        sync(client)
                    raise OSError(errno.EIO, "sync")
                sync(client)

            with patch.object(Layer, "sync", fault), self.assertRaises(OSError):
                self.receive(receipt)
            self.check_bytes(SECOND_BYTES if committed else FIRST_BYTES)
            if committed:
                with self.assertRaises(publish.Conflict):
                    self.receive(receipt)
            else:
                self.assertEqual(self.wal.read_bytes(), before)

    @unittest.skipUnless(sys.platform == "linux" and os.getenv("ASTRA_TEST_STRACE") == "1"
                         and shutil.which("strace"), "opt in to Linux strace fault injection")
    def test_native_eio_at_each_sync_boundary(self):
        receipt = self.receive()
        self.advance()
        before = self.wal.read_bytes()
        for syscall, outcome in (("pwrite64:when=1", "old"), ("pwrite64:when=2", "invalid"),
                                 ("fsync:when=3", "complete")):
            with self.subTest(syscall=syscall):
                self.wal.write_bytes(before)
                trace = self.root / "trace"
                wrapper = self.root / "fault"
                args = [shutil.which("strace"), "-qq", "-o", str(trace), "-e", "trace=pwrite64,fsync",
                        "-e", f"inject={syscall}:error=EIO", os.path.abspath(LAYER)]
                wrapper.write_text('#!/bin/sh\nexec ' + shlex.join(args) + ' "$@"\n')
                wrapper.chmod(0o700)
                with self.assertRaises(OSError):
                    self.receive(receipt, binary=wrapper)
                self.assertIn("EIO", trace.read_text())
                if outcome == "invalid":
                    with self.assertRaises(OSError):
                        self.check_bytes(FIRST_BYTES)
                elif outcome == "old":
                    self.assertEqual(self.wal.read_bytes(), before)
                    self.check_bytes(FIRST_BYTES)
                else:
                    self.check_bytes(SECOND_BYTES)
                    with self.assertRaises(publish.Conflict):
                        self.receive(receipt)


if __name__ == "__main__":
    unittest.main()
