"""Native layer + local conditional object fixtures. No network or mount."""

from contextlib import closing
import io
import os
from pathlib import Path
import select
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from labs.layer_sync import apply, coordinator, history, publish
from labs.layer_sync.test_publish import BASE, BUCKET, Error, FILES, PREFIX, REF, SIZES, mirror
from scripts.layer_client import Layer

LAYER = os.getenv("ASTRA_LAYER_BIN")
EXPORT = os.getenv("ASTRA_PACK_BIN")


class Objects:
    """Small process-shared fake. Every successful conditional PUT commits separately."""

    def __init__(self, path, fault=None):
        self.path, self.fault, self.calls = path, fault, []
        with closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE IF NOT EXISTS items (key TEXT PRIMARY KEY, body BLOB, version INTEGER)")

    def get_object(self, *, Bucket, Key):
        assert Bucket == BUCKET
        self.calls.append(("get", Key))
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("SELECT body,version FROM items WHERE key=?", (Key,)).fetchone()
        if not row:
            raise Error(404)
        body, version = row
        return dict(Body=io.BytesIO(body), ContentLength=len(body), ETag=f'"{version}"')

    def boundary(self, step):
        if self.fault == step:
            os.kill(os.getpid(), signal.SIGKILL)
        if (self.fault, step) in (("hold", "before-ref"), ("refresh-hold", "after-rename")):
            print("ready", flush=True)
            if sys.stdin.buffer.read(1) != b"+":
                raise AssertionError("missing test release")

    def put_object(self, *, Bucket, Key, Body, **condition):
        assert Bucket == BUCKET
        self.calls.append(("put", Key))
        kind = "ref" if Key == REF else "pack"
        self.boundary("before-" + kind)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            old = db.execute("SELECT version FROM items WHERE key=?", (Key,)).fetchone()
            if (not old and condition == {"IfNoneMatch": "*"}):
                version = 1
            elif old and Key == REF and condition == {"IfMatch": f'"{old[0]}"'}:
                version = old[0] + 1
            else:
                raise Error(412)
            db.execute("INSERT OR REPLACE INTO items VALUES(?,?,?)", (Key, Body, version))
        self.boundary("after-" + kind)
        return {"ETag": f'"{version}"'}


def child(root, database, fault):
    store = Objects(database, fault)
    save = coordinator._save

    def checkpoint(directory, record):
        if not record["pending"]:
            store.boundary("refresh-before-ack")
        if fault == "refresh-hold" and not record["pending"]:
            replace = os.replace

            def pause(*args, **kwargs):
                replace(*args, **kwargs)
                store.boundary("after-rename")  # Before the directory fsync.

            with patch.object(coordinator.os, "replace", pause):
                return save(directory, record)
        save(directory, record)
        step = "after-intent" if record["pending"] else "after-ack"
        store.boundary("refresh-" + step if fault.startswith("refresh-") else step)

    write = Layer.write

    def stage(client, *args):
        length = write(client, *args)
        store.boundary("refresh-mid-write")
        return length

    try:
        with patch.object(coordinator, "_save", checkpoint):
            outbox = coordinator.Coordinator(root, EXPORT, mirror(store))
            if fault.startswith("refresh-"):
                with patch.object(Layer, "write", stage):
                    outbox.refresh(LAYER, expected=outbox.mirror.load()[0])
            else:
                outbox.publish_next()
    except publish.Conflict:
        return 3
    return 0


@unittest.skipUnless(LAYER and EXPORT, "set ASTRA_LAYER_BIN and ASTRA_PACK_BIN")
class Outbox(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.store = Objects(self.root / "objects")
        self.a = self.new("a")
        self.initial = self.open(self.a).initialize()

    def new(self, name, replay=()):
        path = self.root / name
        (path / "base").mkdir(parents=True)
        for fid, body in FILES.items():
            (path / "base" / str(fid)).write_bytes(body)
        with Layer(LAYER, path) as local:
            self.assertEqual(local.size(2), SIZES[2])
            apply.apply_edits(local, replay)
        return path

    def open(self, path):
        return coordinator.Coordinator(path, EXPORT, mirror(self.store))

    def write(self, path, offset, value, *, crash=False):
        with Layer(LAYER, path) as local:
            local.write(2, offset, value)
            local.sync()
            if crash:
                local.process.kill()
                local.process.wait(5)
                local._dispose()
        return (path / "layer.wal").stat().st_size

    def worker(self, fault):
        return subprocess.Popen(
            [sys.executable, "-IB", __file__, "--worker", self.a, self.store.path, fault],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env={"ASTRA_LAYER_BIN": LAYER, "ASTRA_PACK_BIN": EXPORT},
        )

    def kill_at(self, fault):
        with self.worker(fault) as worker:
            _, err = worker.communicate(timeout=20)
            self.assertEqual(worker.returncode, -signal.SIGKILL, err)

    def replay(self):
        m = mirror(self.store)
        head, _ = m.load()
        return apply.verify_chain(lambda k: m.fetch(bytes.fromhex(k.split("/")[1])),
                                  head, apply.ZERO, 0, BASE, SIZES)[1]

    def test_synced_but_never_sent_suffix_survives_restart(self):
        self.write(self.a, 0, b"S")
        first = self.open(self.a).publish_next()
        self.write(self.a, 1, b"A", crash=True)
        end = self.write(self.a, 2, b"N")
        ack = self.open(self.a).publish_next()
        self.assertEqual((ack.cursor, ack.sequence), (end, first.sequence + 1))
        self.assertEqual(self.replay(), [(2, 0, b"S"), (2, 1, b"A"), (2, 2, b"N")])
        self.assertEqual(self.open(self.a).publish_next(), ack)

    def test_hard_crash_freezes_exact_end_while_later_writes_queue(self):
        edits = []
        for index, fault in enumerate(("after-intent", "before-pack", "after-pack", "before-ref", "after-ref")):
            with self.subTest(fault=fault):
                end = self.write(self.a, 0, bytes([index]))
                self.kill_at(fault)
                later = self.write(self.a, 1, b"Y")
                ack = self.open(self.a).publish_next()
                self.assertEqual(ack.cursor, end)
                edits.append((2, 0, bytes([index])))
                self.assertEqual(self.replay(), edits)
                self.assertEqual(self.open(self.a).publish_next().cursor, later)
                edits.append((2, 1, b"Y"))
                self.assertEqual(self.replay(), edits)
        self.write(self.a, 2, b"Z")
        self.kill_at("after-ack")
        self.assertEqual(self.open(self.a).publish_next().sequence, 11)
        self.assertEqual(mirror(self.store).load()[1], '"11"')

    def test_same_root_excludes_another_process_and_rival_wins_without_reparenting(self):
        rival = self.new("b")
        self.open(rival).initialize()
        self.write(self.a, 0, b"A")
        self.write(rival, 0, b"B")
        with self.worker("hold") as worker:
            try:
                self.assertTrue(select.select([worker.stdout], [], [], 10)[0])
                self.assertEqual(worker.stdout.readline(), b"ready\n")
                with self.assertRaises(BlockingIOError):
                    self.open(self.a).publish_next()
                won = self.open(rival).publish_next()
                _, err = worker.communicate(b"+", timeout=20)
                self.assertEqual(worker.returncode, 3, err)
            finally:
                if worker.poll() is None:
                    worker.kill()
        with self.assertRaises(publish.Conflict):
            self.open(self.a).publish_next()
        self.assertEqual(mirror(self.store).load()[0], won.digest)
        self.assertEqual(self.replay(), [(2, 0, b"B")])
        with Layer(LAYER, self.a, readonly=True) as local:
            self.assertEqual(local.read(2, 0, 1), b"A")

    def test_crash_after_ref_and_peer_advance_acknowledges_only_original_ancestor(self):
        end = self.write(self.a, 0, b"A")
        self.kill_at("after-ref")
        accepted, _ = mirror(self.store).load()
        history.pin(mirror(self.store), "kept", BASE, SIZES, expected=accepted)
        self.store.calls.clear()
        b = self.new("b", self.replay())
        self.open(b).initialize(expected=accepted)
        self.write(b, 0, b"B")
        second = self.open(b).publish_next()
        self.write(self.a, 1, b"C")
        ack = self.open(self.a).publish_next()
        self.assertEqual(ack, coordinator.Progress(accepted, 1, end, True))
        with self.assertRaises(publish.Conflict):
            self.open(self.a).publish_next()
        self.assertEqual(mirror(self.store).load()[0], second.digest)
        self.assertEqual(self.replay(), [(2, 0, b"A"), (2, 0, b"B")])
        self.assertFalse(any("/pins/" in key for _, key in self.store.calls))
        self.assertEqual(history.resolve(mirror(self.store), "kept", BASE, SIZES).digest, accepted)

    def test_enrollment_does_not_assume_ack_from_eof_or_head(self):
        self.write(self.a, 0, b"A")
        winner = self.open(self.a).publish_next()
        with self.assertRaises(FileExistsError):
            self.open(self.a).initialize(expected=winner.digest)
        for edits in ([], [(2, 0, b"B")]):
            other = self.new("peer-" + str(len(edits)), edits)
            with self.assertRaises(publish.Conflict):
                self.open(other).initialize(expected=winner.digest)
            with self.assertRaises(FileNotFoundError):
                self.open(other).publish_next()

    def peer(self):
        b = self.new("b")
        self.open(b).initialize()
        self.write(b, 0, b"A")
        return b, self.open(b).publish_next()

    def test_refresh_recovers_exactly_once_after_process_death(self):
        b = self.new("b")
        self.open(b).initialize()
        wal = self.a / "layer.wal"
        for number, fault in enumerate(("after-intent", "mid-write", "before-ack", "after-ack"), 1):
            with self.subTest(fault=fault):
                data = bytes([64 + number])
                with Layer(LAYER, b) as writer:
                    apply.apply_edits(writer, [(2, 0, data), (2, 1, data)])
                head = self.open(b).publish_next()
                before = wal.read_bytes()
                self.kill_at("refresh-" + fault)
                crashed = wal.read_bytes()
                if fault in ("after-intent", "mid-write"):
                    self.assertEqual(crashed, before)
                else:
                    self.assertGreater(len(crashed), len(before))
                if fault != "after-ack":
                    with self.assertRaises(publish.Conflict):
                        self.open(self.a).publish_next()
                ack = self.open(self.a).refresh(LAYER, expected=head.digest)
                self.assertEqual(ack, self.open(self.a).publish_next())
                self.assertEqual(ack, self.open(self.a).refresh(LAYER, expected=head.digest))
                self.assertEqual(wal.read_bytes().count(b"BATCH/1\n"), number)
                if fault in ("before-ack", "after-ack"):
                    self.assertEqual(wal.read_bytes(), crashed)
                with Layer(LAYER, self.a, readonly=True) as observer:
                    self.assertEqual(observer.read(2, 0, 2), data * 2)
                with self.open(self.a)._locked() as directory:
                    state = coordinator._read(directory)
                self.assertEqual(state["records"], number * 2)
                self.assertEqual(state["seal"], wal.read_bytes()[8:40].hex())
                self.assertIsNone(state["pending"])

    def test_refresh_never_retires_equal_length_offline_data(self):
        _, head = self.peer()
        self.kill_at("refresh-after-intent")
        self.write(self.a, 0, b"X")
        wal = self.a / "layer.wal"
        before = wal.read_bytes()
        with self.assertRaises(publish.Conflict):
            self.open(self.a).refresh(LAYER, expected=head.digest)
        with self.assertRaises(publish.Conflict):
            self.open(self.a).publish_next()
        self.assertEqual(wal.read_bytes(), before)

    def test_refresh_blocks_pending_upload_and_another_coordinator(self):
        self.write(self.a, 0, b"X")
        with self.assertRaises(publish.Conflict):
            self.open(self.a).refresh(LAYER, expected=apply.ZERO)
        self.kill_at("after-intent")
        with self.assertRaises(publish.Conflict):
            self.open(self.a).refresh(LAYER, expected=apply.ZERO)
        with self.open(self.a)._locked(), self.assertRaises(BlockingIOError):
            self.open(self.a).refresh(LAYER, expected=apply.ZERO)
        self.assertEqual(self.open(self.a).publish_next().sequence, 1)

    def test_refresh_excludes_writer_and_rechecks_writes_during_fetch(self):
        _, head = self.peer()
        outbox = self.open(self.a)
        with Layer(LAYER, self.a) as other:
            other.sync()
            with self.assertRaises(OSError):
                outbox.refresh(LAYER, expected=head.digest)
        fetch = outbox.mirror.fetch

        def racing_writer(digest):
            self.write(self.a, 0, b"X")
            return fetch(digest)

        with patch.object(outbox.mirror, "fetch", racing_writer), self.assertRaises(publish.Conflict):
            outbox.refresh(LAYER, expected=head.digest)
        with Layer(LAYER, self.a, readonly=True) as reader:
            self.assertEqual(reader.read(2, 0, 1), b"X")

    def test_head_advance_before_sync_refuses_writes_then_catches_up_in_one_batch(self):
        b, first = self.peer()
        outbox = self.open(self.a)
        fetch = outbox.mirror.fetch

        def advancing_peer(digest):
            self.write(b, 1, b"B")
            self.open(b).publish_next()
            return fetch(digest)

        with patch.object(outbox.mirror, "fetch", advancing_peer), self.assertRaises(publish.Conflict):
            outbox.refresh(LAYER, expected=first.digest)
        wal = self.a / "layer.wal"
        self.assertEqual(wal.stat().st_size, self.initial.cursor)
        latest, _ = mirror(self.store).load()
        with self.assertRaises(publish.Conflict):
            outbox.refresh(LAYER, expected=first.digest)
        current = outbox.refresh(LAYER, expected=latest)
        self.assertEqual(current.sequence, 2)
        self.assertEqual(wal.read_bytes().count(b"BATCH/1\n"), 1)
        with Layer(LAYER, self.a, readonly=True) as reader:
            self.assertEqual(reader.read(2, 0, 2), b"AB")

    def test_head_advance_after_sync_retires_only_the_verified_ancestor(self):
        b, first = self.peer()
        self.kill_at("refresh-before-ack")
        self.write(b, 1, b"B")
        second = self.open(b).publish_next()
        with self.assertRaises(publish.Conflict):
            self.open(self.a).refresh(LAYER, expected=second.digest)
        old = self.open(self.a).refresh(LAYER, expected=first.digest)
        self.assertTrue(old.behind)
        with self.assertRaises(publish.Conflict):
            self.open(self.a).publish_next()
        new = self.open(self.a).refresh(LAYER, expected=second.digest)
        self.assertEqual(new, self.open(self.a).publish_next())
        self.assertEqual(new.sequence, 2)

    def test_descendant_during_receipt_rename_survives_receiver_death(self):
        b, first = self.peer()
        with self.worker("refresh-hold") as worker:
            try:
                self.assertTrue(select.select([worker.stdout], [], [], 10)[0])
                self.assertEqual(worker.stdout.readline(), b"ready\n")
                self.write(b, 1, b"B")
                second = self.open(b).publish_next()
            finally:
                worker.kill()
                _, err = worker.communicate(timeout=20)
            self.assertEqual(worker.returncode, -signal.SIGKILL, err)

        live = mirror(self.store).load()
        with self.assertRaises(publish.Conflict):
            self.open(self.a).publish_next()
        with self.assertRaises(publish.Conflict):
            self.open(self.a).refresh(LAYER, expected=first.digest)
        ack = self.open(self.a).refresh(LAYER, expected=second.digest)
        self.assertEqual((ack.digest, ack.sequence, ack.behind), (second.digest, 2, False))
        self.assertEqual(ack.cursor, (self.a / "layer.wal").stat().st_size)
        self.assertEqual(mirror(self.store).load(), live)
        self.write(self.a, 2, b"C")
        self.assertEqual(self.open(self.a).publish_next().sequence, 3)
        self.assertEqual(self.replay(), [(2, 0, b"A"), (2, 1, b"B"), (2, 2, b"C")])

    def test_successive_crashes_crossing_two_descendants_do_not_duplicate_a_batch(self):
        b, first = self.peer()
        self.kill_at("refresh-after-intent")
        self.write(b, 1, b"B")
        second = self.open(b).publish_next()
        # The first target moved before local staging. Recovery may clear only
        # its untouched intent, leaving the original empty cursor intact.
        with self.assertRaises(publish.Conflict):
            self.open(self.a).refresh(LAYER, expected=first.digest)
        wal = self.a / "layer.wal"
        self.assertEqual(wal.stat().st_size, self.initial.cursor)
        self.kill_at("refresh-before-ack")
        synced = wal.read_bytes()
        self.assertEqual(synced.count(b"BATCH/1\n"), 1)
        self.write(b, 2, b"C")
        third = self.open(b).publish_next()
        live = mirror(self.store).load()
        self.store.calls.clear()
        recovered = self.open(self.a).refresh(LAYER, expected=second.digest)
        self.assertEqual(recovered, coordinator.Progress(second.digest, 2, len(synced), True))
        self.assertEqual(wal.read_bytes(), synced)
        with self.assertRaises(publish.Conflict):
            self.open(self.a).publish_next()
        current = self.open(self.a).refresh(LAYER, expected=third.digest)
        self.assertEqual((current.digest, current.sequence, current.behind), (third.digest, 3, False))
        self.assertEqual(self.open(self.a).publish_next(), current)
        self.assertEqual(wal.read_bytes().count(b"BATCH/1\n"), 2)
        with Layer(LAYER, self.a, readonly=True) as reader:
            self.assertEqual(reader.read(2, 0, 3), b"ABC")
        self.assertEqual(mirror(self.store).load(), live)
        self.assertFalse(any(method == "put" for method, _ in self.store.calls))

    def test_later_local_writes_block_recovery_without_losing_either_branch(self):
        b, first = self.peer()
        self.kill_at("refresh-before-ack")
        self.write(self.a, 1, b"X")
        self.write(b, 1, b"B")
        second = self.open(b).publish_next()
        live = mirror(self.store).load()
        paths = (self.a / "layer.wal", self.a / coordinator._STATE)
        before = [p.read_bytes() for p in paths]
        for head in (first, second):
            with self.assertRaises(publish.Conflict):
                self.open(self.a).refresh(LAYER, expected=head.digest)
        with self.assertRaises(publish.Conflict):
            self.open(self.a).publish_next()
        self.assertEqual([p.read_bytes() for p in paths], before)
        with Layer(LAYER, self.a, readonly=True) as reader:
            self.assertEqual(reader.read(2, 0, 2), b"AX")
        self.assertEqual(mirror(self.store).load(), live)
        self.assertEqual(self.replay(), [(2, 0, b"A"), (2, 1, b"B")])

    def test_unproven_head_after_sync_cannot_clear_receive_intent(self):
        _, head = self.peer()
        outbox = self.open(self.a)
        live = outbox.mirror.load()
        with patch.object(outbox.mirror, "load", side_effect=[live, live, publish.INITIAL]):
            with self.assertRaises(ValueError):
                outbox.refresh(LAYER, expected=head.digest)
        with self.assertRaises(publish.Conflict):
            self.open(self.a).publish_next()
        before = (self.a / "layer.wal").read_bytes()
        self.assertEqual(self.open(self.a).refresh(LAYER, expected=head.digest).sequence, 1)
        self.assertEqual((self.a / "layer.wal").read_bytes(), before)

    def test_receipt_replace_error_keeps_pending_until_exact_recovery(self):
        _, first = self.peer()
        replace = os.replace
        calls = 0

        def fail_second(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("receipt replacement failed")
            return replace(*args, **kwargs)

        with patch.object(coordinator.os, "replace", fail_second), self.assertRaisesRegex(OSError, "receipt"):
            self.open(self.a).refresh(LAYER, expected=first.digest)
        wal = (self.a / "layer.wal").read_bytes()
        with self.assertRaises(publish.Conflict):
            self.open(self.a).publish_next()
        self.assertEqual(self.open(self.a).refresh(LAYER, expected=first.digest).sequence, 1)
        self.assertEqual((self.a / "layer.wal").read_bytes(), wal)

    def test_legacy_record_and_batched_remote_suffix(self):
        b, one = self.peer()
        outbox = self.open(self.a)
        outbox.refresh(LAYER, expected=one.digest)
        with outbox._locked() as directory:
            record = coordinator._read(directory)
            del record["records"], record["seal"]
            coordinator._save(directory, record)
        for index in range(1, 3):
            self.write(b, index, bytes([65 + index]))
            latest = self.open(b).publish_next()
        self.assertEqual(outbox.refresh(LAYER, expected=latest.digest).sequence, 3)
        with outbox._locked() as directory:
            state = coordinator._read(directory)
        raw = (self.a / "layer.wal").read_bytes()
        self.assertEqual(state["records"], 3)
        self.assertEqual(state["seal"], raw[8:40].hex())
        self.assertEqual(raw.count(b"BATCH/1\n"), 2)
        self.write(self.a, 3, b"D")
        self.assertEqual(outbox.publish_next().sequence, 4)
        self.assertEqual(self.replay(), [(2, i, bytes([65 + i])) for i in range(4)])

    def test_missing_ancestor_never_stages_any_edits(self):
        b, first = self.peer()
        self.write(b, 1, b"B")
        latest = self.open(b).publish_next()
        with closing(sqlite3.connect(self.store.path)) as db, db:
            db.execute("DELETE FROM items WHERE key=?", (f"{PREFIX}/layers/{first.digest.hex()}",))
        with self.assertRaises(FileNotFoundError):
            self.open(self.a).refresh(LAYER, expected=latest.digest)
        self.assertEqual((self.a / "layer.wal").stat().st_size, self.initial.cursor)
        with self.open(self.a)._locked() as directory:
            self.assertIsNone(coordinator._read(directory)["pending"])

    def test_no_ack_for_replaced_wal_copied_root_damaged_record_or_wrong_scope(self):
        self.write(self.a, 0, b"A")
        self.kill_at("after-pack")
        self.store.calls.clear()
        duplicate = shutil.copytree(self.a, self.root / "duplicate")
        with self.assertRaises(ValueError):
            self.open(duplicate).publish_next()
        other = publish.Mirror(self.store, BUCKET, PREFIX + "/other", base=BASE, sizes=SIZES)
        with self.assertRaises(ValueError):
            coordinator.Coordinator(self.a, EXPORT, other).publish_next()
        wal = self.a / "layer.wal"
        wal.rename(self.a / "held")
        shutil.copyfile(self.a / "held", wal)
        with self.assertRaises(ValueError):
            self.open(self.a).publish_next()
        record = self.a / coordinator._STATE
        record.write_bytes(record.read_bytes()[:-1])
        with self.assertRaises(ValueError):
            self.open(self.a).publish_next()
        self.assertEqual(self.store.calls, [])

    def test_open_writer_exposes_only_sealed_edits_and_rechecks_the_prefix(self):
        uploader = self.open(self.a)
        with Layer(LAYER, self.a) as writer:
            writer.write(2, 0, b"A")
            self.assertEqual(uploader.publish_next(), self.initial)
            writer.sync()
            self.assertEqual(uploader.publish_next().sequence, 1)
        self.store.calls.clear()
        with (self.a / "layer.wal").open("r+b") as log:
            log.seek(40)
            log.write(b"!")
        with self.assertRaises(ValueError):
            self.open(self.a).publish_next()
        self.assertEqual(self.store.calls, [])

    def test_swapped_root_cannot_supply_another_writers_log(self):
        self.write(self.a, 0, b"A")
        rival = self.new("b")
        self.write(rival, 0, b"B")
        uploader = self.open(self.a)
        original = uploader._tool

        def substitute(*args):
            self.a.rename(self.root / "moved")
            rival.rename(self.a)
            return original(*args)

        with patch.object(uploader, "_tool", substitute), self.assertRaises(ValueError):
            uploader.publish_next()
        self.assertEqual(mirror(self.store).load(), publish.INITIAL)

    def test_reply_alone_cannot_retire_the_intent(self):
        end = self.write(self.a, 0, b"A")
        uploader = self.open(self.a)
        with patch.object(uploader.mirror, "publish", return_value=(b"x" * 32, "tag")):
            with self.assertRaises(publish.Conflict):
                uploader.publish_next()
        self.write(self.a, 1, b"B")
        self.assertEqual(self.open(self.a).publish_next().cursor, end)
        self.assertEqual(self.replay(), [(2, 0, b"A")])

    def test_head_alone_cannot_retire_a_missing_object(self):
        end = self.write(self.a, 0, b"A")
        self.kill_at("after-ref")
        digest, _ = mirror(self.store).load()
        key = f"{PREFIX}/layers/{digest.hex()}"
        with closing(sqlite3.connect(self.store.path)) as db:
            with db:
                row = db.execute("SELECT * FROM items WHERE key=?", (key,)).fetchone()
                db.execute("DELETE FROM items WHERE key=?", (key,))
            with self.assertRaises(FileNotFoundError):
                self.open(self.a).publish_next()
            with db:
                db.execute("INSERT INTO items VALUES(?,?,?)", row)
        self.write(self.a, 1, b"B")
        self.assertEqual(self.open(self.a).publish_next().cursor, end)
        self.assertEqual(self.replay(), [(2, 0, b"A")])


if __name__ == "__main__":
    if len(sys.argv) == 5 and sys.argv[1] == "--worker":
        raise SystemExit(child(*sys.argv[2:]))
    unittest.main(verbosity=2)
