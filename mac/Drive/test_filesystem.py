"""Exercise two independent kernel-facing filesystems against a real gateway."""

import base64
import contextlib
import errno
import hashlib
import io
import json
import os
import random
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path[:0] = [str(HERE), str(ROOT / "scripts"), str(HERE.parent / "Tests")]
import astra
from filesystem import FileSystem, changed_part
from journal import Attempt, PAGE
from test_workspace_api import gateway


class DriveCase(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.folder = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="astra-journal-"))).resolve()
        self.port = stack.enter_context(gateway(self.folder, dict(os.environ), max_upload=128 << 20))
        self.url = f"http://127.0.0.1:{self.port}"
        self.left, self.right = self.connect("left"), self.connect("right")

    def connect(self, name, role="agent", ref="main"):
        token = (self.folder / f"tokens/{role}.token").read_text().strip()
        api = astra.Gateway.session(self.url, token)
        self.addCleanup(api.close)
        fs = FileSystem(api, ref, self.folder / name, delay=0)
        self.addCleanup(fs.close)
        return fs

    def create(self, fs, name, data, parent=1, *, publish=True):
        ino = fs.create(parent, name, 0o644, exclusive=True)
        for pos in range(0, len(data), PAGE):
            fs.write(ino, pos, data[pos : pos + PAGE])
        fs.fsync(ino)
        if publish:
            self.assertTrue(fs.synchronize(force=True))
        return ino


class Drive(DriveCase):
    def test_cross_machine_and_stale_writer(self):
        a, b = self.left, self.right
        # Independent clients with the same original version and different edits.
        left = self.create(a, "sample.mov", b"begin")
        before = a.pin
        b.synchronize()
        right = b.lookup(1, "sample.mov")
        self.assertEqual(b.read(right, 0, 5), b"begin")
        a.write(left, 0, b"alpha")
        b.write(right, 0, b"bravo")
        self.assertTrue(a.synchronize())
        self.assertTrue(b.synchronize())
        a.synchronize()
        self.assertEqual(len(a.readdir(1)), 2)
        self.assertEqual(b.status()["conflicts"], 1)
        self.assertEqual({a.read(i, 0, 5) for _, i in a.readdir(1)}, {b"alpha", b"bravo"})
        self.assertEqual(a.read(a.lookup(1, "sample.mov"), 0, 5), b"alpha")
        past = self.connect("pinned", ref=before)
        self.assertEqual(past.read(past.lookup(1, "sample.mov"), 0, 5), b"begin")
        with self.assertRaises(OSError) as ro:
            past.write(past.lookup(1, "sample.mov"), 0, b"x")
        self.assertEqual(ro.exception.errno, errno.EROFS)

    def test_finder_atomic_save_rename_and_remote_delete(self):
        a, b = self.left, self.right
        d = a.create(1, "Cuts", 0o755, directory=True)
        self.create(a, "notes.txt", b"saved", d)
        b.synchronize()
        self.create(a, ".editor.tmp", b"edited", d, publish=False)
        a.rename(d, ".editor.tmp", d, "notes.txt")
        self.assertEqual(a.read(a.lookup(d, "notes.txt"), 0, 6), b"edited")
        a.synchronize()
        b.synchronize()
        other = b.lookup(1, "Cuts")
        self.assertEqual(b.read(b.lookup(other, "notes.txt"), 0, 10), b"edited")
        self.assertEqual([n for n, _ in b.readdir(other)], ["notes.txt"])
        b.rename(other, "notes.txt", other, "script.txt")
        b.rename(1, "Cuts", 1, "Shots")
        a.synchronize()
        new = a.lookup(1, "Shots")
        self.assertEqual(a.read(a.lookup(new, "script.txt"), 0, 10), b"edited")
        with self.assertRaises(OSError) as nonempty:
            a.remove(1, "Shots", directory=True)
        self.assertEqual(nonempty.exception.errno, errno.ENOTEMPTY)
        a.remove(new, "script.txt")
        a.remove(1, "Shots", directory=True)
        b.synchronize()
        self.assertEqual(b.readdir(1), [])

    def test_offline_save_reconnect_with_wal(self):
        a, b = self.left, self.right
        ino = self.create(a, "offline.txt", b"new", publish=False)
        with patch.object(a.remote, "head", side_effect=astra.Interrupted("offline")):
            with self.assertRaises(astra.Interrupted):
                a.synchronize()
            a.write(ino, 3, b" bytes")
            a.fsync(ino)
        a.close()
        resumed = self.connect("left")
        self.assertEqual(resumed.status()["pending"], 1)
        self.assertEqual(resumed.read(resumed.lookup(1, "offline.txt"), 0, 99), b"new bytes")
        self.assertTrue(resumed.synchronize())
        b.synchronize()
        self.assertEqual(b.read(b.lookup(1, "offline.txt"), 0, 99), b"new bytes")
        self.assertEqual(resumed.status()["pending"], 0)

    def test_write_during_publication(self):
        a, b = self.left, self.right
        ino = self.create(a, "work", b"first", publish=False)
        entered, release = threading.Event(), threading.Event()
        old = a._publish
        errors = []

        def slow(stream, base):
            entered.set()
            self.assertTrue(release.wait(8))
            return old(stream, base)

        def push():
            try:
                a.synchronize()
            except Exception as exc:  # noqa: BLE001 - recheck any background error on the test thread
                errors.append(exc)

        with patch.object(a, "_publish", slow):
            writer = threading.Thread(target=push)
            writer.start()
            try:
                self.assertTrue(entered.wait(5))
                a.write(ino, 0, b"second")
            finally:
                release.set()
                writer.join(20)
        self.assertFalse(writer.is_alive())
        self.assertFalse(errors, errors)
        self.assertEqual(a.status()["pending"], 1)
        b.synchronize()
        self.assertEqual(b.read(b.lookup(1, "work"), 0, 50), b"first")
        self.assertEqual(a.read(ino, 0, 50), b"second")
        self.assertTrue(a.synchronize())
        b.synchronize()
        self.assertEqual(b.read(b.lookup(1, "work"), 0, 50), b"second")

    def test_lost_upload_receipt_then_another_commit(self):
        a, b = self.left, self.right
        data = b"v" * (PAGE * 3 + 1)
        self.create(a, "take", data, publish=False)
        transfer = astra.transfer

        def lost(*args):
            transfer(*args)
            raise astra.Interrupted("lost commit reply")

        with patch.object(astra, "transfer", lost), self.assertRaises(astra.Interrupted):
            a.synchronize()
        b.synchronize()
        self.create(b, "other", b"another save")
        a.close()
        before = b.api.json("meter")
        resumed = self.connect("left")
        self.assertFalse(resumed.synchronize())
        self.assertEqual(resumed.status()["conflicts"], 0)
        self.assertEqual(resumed.status()["pending"], 0)
        self.assertEqual(resumed.pin, b.pin)
        self.assertEqual(b.api.json("meter"), before)
        self.assertEqual(resumed.read(resumed.lookup(1, "take"), 0, len(data)), data)

    def _uncertain_create(self, name):
        fs = self.left
        ino = self.create(fs, name, b"first", publish=False)
        transfer = astra.transfer

        def lost(*args):
            transfer(*args)
            raise astra.Interrupted("lost create acknowledgment")

        with patch.object(astra, "transfer", lost), self.assertRaises(astra.Interrupted):
            fs.synchronize()
        fs.changed.clear()
        return ino

    def test_uncertain_create_blocks_delete_until_its_receipt_is_recovered(self):
        a, b = self.left, self.right
        self._uncertain_create("work")
        with self.assertRaises(OSError) as pending:
            a.remove(1, "work")
        self.assertEqual(pending.exception.errno, errno.EAGAIN)
        self.assertTrue(a.changed.is_set())
        self.assertEqual(a.status()["pending"], 1)
        self.assertFalse(a.synchronize())
        self.assertEqual(a.status()["pending"], 0)
        a.remove(1, "work")
        b.refresh()
        self.assertEqual(b.readdir(1), [])
        self.assertEqual(a.readdir(1), [])

    def test_uncertain_create_then_new_write_and_rename_survive_restart(self):
        a, b = self.left, self.right
        ino = self._uncertain_create("work")
        a.write(ino, 0, b"second")
        with self.assertRaises(OSError) as pending:
            a.rename(1, "work", 1, "final")
        self.assertEqual(pending.exception.errno, errno.EAGAIN)
        self.assertEqual(a.read(ino, 0, 10), b"second")
        a.close()
        resumed = self.connect("left")
        self.assertEqual(resumed.status()["pending"], 1)
        self.assertEqual(resumed.status()["conflicts"], 0)
        resumed.rename(1, "work", 1, "final")
        self.assertTrue(resumed.synchronize())
        self.assertFalse(resumed.synchronize())
        b.refresh()
        self.assertEqual([name for name, _ in b.readdir(1)], ["final"])
        self.assertEqual(b.read(b.lookup(1, "final"), 0, 10), b"second")

    def test_uncertain_target_blocks_atomic_replacement_until_reconciled(self):
        a, b = self.left, self.right
        self._uncertain_create("work")
        self.create(a, "temporary", b"replacement", publish=False)
        with self.assertRaises(OSError) as pending:
            a.rename(1, "temporary", 1, "work")
        self.assertEqual(pending.exception.errno, errno.EAGAIN)
        a.refresh()
        a.rename(1, "temporary", 1, "work")
        self.assertTrue(a.synchronize())
        b.refresh()
        self.assertEqual([name for name, _ in b.readdir(1)], ["work"])
        self.assertEqual(b.read(b.lookup(1, "work"), 0, 50), b"replacement")

    def test_lost_patch_reply_checks_just_the_changed_page(self):
        a = self.left
        size, pos = PAGE * 65, PAGE * 37 + 5
        ino = self.create(a, "scene", b"a" * size)
        a.write(ino, pos, b"edited")
        send = a.remote.json

        def lost(route, *args, **kwargs):
            reply = send(route, *args, **kwargs)
            if route == "patch":
                raise astra.Interrupted("lost patch reply")
            return reply

        with patch.object(a.remote, "json", lost), self.assertRaises(astra.Interrupted):
            a.synchronize()
        a.close()
        before = self.right.api.json("meter")
        resumed = self.connect("left")
        self.assertEqual(resumed.status()["pending"], 0)
        self.assertEqual(resumed.status()["conflicts"], 0)
        self.assertFalse(resumed.synchronize())
        after = self.right.api.json("meter")
        self.assertEqual(after["file_bytes"] - before["file_bytes"], PAGE)
        self.assertEqual(after["upload_bytes"], before["upload_bytes"])
        self.assertEqual(after["patches"], 1)
        self.assertEqual(resumed.read(resumed.lookup(1, "scene"), pos, 6), b"edited")

    def test_lost_reply_preserves_a_newer_generation(self):
        a, b = self.left, self.right
        ino = self.create(a, "work", b"first")
        a.write(ino, 0, b"alpha")
        send = a.remote.json

        def lost(route, *args, **kwargs):
            reply = send(route, *args, **kwargs)
            if route == "patch":
                a.write(ino, 0, b"bravo")
                raise astra.Interrupted("lost patch reply")
            return reply

        with patch.object(a.remote, "json", lost), self.assertRaises(astra.Interrupted):
            a.synchronize()
        b.synchronize()
        self.assertEqual(b.read(b.lookup(1, "work"), 0, 5), b"alpha")
        a.close()
        resumed = self.connect("left")
        self.assertEqual(resumed.status()["pending"], 1)
        self.assertEqual(resumed.status()["conflicts"], 0)
        self.assertEqual(resumed.read(resumed.lookup(1, "work"), 0, 5), b"bravo")
        self.assertTrue(resumed.synchronize())
        b.synchronize()
        self.assertEqual(b.read(b.lookup(1, "work"), 0, 5), b"bravo")
        self.assertEqual(len(b.readdir(1)), 1)

    def test_newer_local_and_remote_changes_after_lost_ack_both_survive(self):
        a, b = self.left, self.right
        ino = self.create(a, "work", b"first")
        a.write(ino, 0, b"alpha")
        send = a.remote.json

        def lost(route, *args, **kwargs):
            reply = send(route, *args, **kwargs)
            if route == "patch":
                raise astra.Interrupted("lost patch reply")
            return reply

        with patch.object(a.remote, "json", lost), self.assertRaises(astra.Interrupted):
            a.synchronize()
        a.write(ino, 0, b"local")
        b.synchronize()
        b.write(b.lookup(1, "work"), 0, b"other")
        self.assertTrue(b.synchronize())
        a.close()
        resumed = self.connect("left")
        self.assertEqual(resumed.status()["conflicts"], 1)
        self.assertEqual(resumed.status()["pending"], 1)
        self.assertTrue(resumed.synchronize())
        b.synchronize()
        self.assertEqual({b.read(i, 0, 5) for _, i in b.readdir(1)}, {b"local", b"other"})
        self.assertEqual(b.read(b.lookup(1, "work"), 0, 5), b"other")

    def test_truncate_ack_survives_interrupted_tree_fetch(self):
        a = self.left
        ino = self.create(a, "work", b"t" * (PAGE * 6))
        a.setattr(ino, size=PAGE * 3)
        with (
            patch.object(a.remote, "tree", side_effect=astra.Interrupted("offline")),
            self.assertRaises(astra.Interrupted),
        ):
            a.synchronize()
        a.close()
        resumed = self.connect("left")
        self.assertEqual(resumed.status()["pending"], 0)
        self.assertEqual(resumed.status()["conflicts"], 0)
        self.assertEqual(resumed.status()["received"], 2 * PAGE)
        self.assertEqual(resumed.getattr(resumed.lookup(1, "work"))["size"], PAGE * 3)

    def test_matching_message_alone_cannot_discard_an_edit(self):
        a = self.left
        ino = self.create(a, "work", b"first")
        a.write(ino, 0, b"saved")
        send = a.remote.json

        def competing(route, *args, **kwargs):
            if route == "patch":
                other = dict(args[0], parts=[{"offset": 0, "data": base64.b64encode(b"other").decode()}])
                send(route, other, **kwargs)
                raise astra.Interrupted("lost reply")
            return send(route, *args, **kwargs)

        with patch.object(a.remote, "json", competing), self.assertRaises(astra.Interrupted):
            a.synchronize()
        a.refresh()
        self.assertEqual(a.status()["conflicts"], 1)
        self.assertEqual(a.status()["pending"], 1)
        self.assertEqual({a.read(i, 0, 5) for _, i in a.readdir(1)}, {b"saved", b"other"})
        self.assertTrue(a.synchronize())
        self.assertEqual(a.read(a.lookup(1, "work"), 0, 5), b"other")

    def legacy_upload(self):
        """Reproduce the pre-upgrade journal and separate permissions call."""
        a = self.left
        data = b"private data"
        ino = a.create(1, "private", 0o600)
        a.write(ino, 0, data)
        edit, = a.journal.edits()
        attempt = Attempt(edit, a.pin, "Legacy upload", sha256=hashlib.sha256(data).hexdigest())
        a._record(attempt)
        self.assertNotIn("atomic_metadata", a.journal._evidence(attempt))
        payload = a._upload_payload(attempt)
        self.assertNotIn("mode", payload)
        commit = astra.transfer(a.remote, io.BytesIO(data), payload, lambda: None)
        self.assertEqual(a.api.tree(commit)["entries"][0]["mode"], 0o644)
        a.remote.json("apply", {
            "branch": "main", "base": commit, "message": "Save file permissions",
            "ops": [{"op": "chmod", "path": "private", "mode": 0o600}],
        }, repeat=False)

    def test_content_ack_before_interrupted_permissions(self):
        a = self.left
        send = a.remote.json

        def offline(route, *args, **kwargs):
            if route == "apply":
                raise astra.Interrupted("connection unavailable")
            return send(route, *args, **kwargs)

        with patch.object(a.remote, "json", offline), self.assertRaises(astra.Interrupted):
            self.legacy_upload()
        a.close()
        before = self.right.api.json("meter")
        resumed = self.connect("left")
        self.assertEqual(resumed.status()["pending"], 1)
        self.assertEqual(resumed.status()["conflicts"], 0)
        self.assertTrue(resumed.synchronize())
        self.assertEqual(self.right.api.json("meter"), before)
        self.right.synchronize()
        found = self.right.lookup(1, "private")
        self.assertEqual(self.right.getattr(found)["mode"], 0o600)
        self.assertEqual(self.right.read(found, 0, 100), b"private data")

    def test_permissions_won_but_reply_was_lost(self):
        a = self.left
        send = a.remote.json

        def lost(route, *args, **kwargs):
            reply = send(route, *args, **kwargs)
            if route == "apply":
                raise astra.Interrupted("lost permissions reply")
            return reply

        with patch.object(a.remote, "json", lost), self.assertRaises(astra.Interrupted):
            self.legacy_upload()
        before = a.api.head("main")
        self.assertFalse(a.synchronize())
        self.assertEqual(a.pin, before)
        self.assertEqual(a.status()["pending"], 0)
        self.assertEqual(a.status()["conflicts"], 0)
        self.assertEqual(a.getattr(a.lookup(1, "private"))["mode"], 0o600)

    def test_sparse_real_name_random_writes_and_truncation(self):
        a, b = self.left, self.right
        rng = random.Random(702)
        data = bytearray(rng.randbytes(12 * 1024 * 1024 + 714))
        self.create(a, "scene.blend", bytes(data))
        b.synchronize()
        ino = b.lookup(1, "scene.blend")
        self.assertEqual(b.getattr(ino)["size"], len(data))
        self.assertEqual(b.status()["received"], 0)
        self.assertEqual(b.read(ino, len(data) - 100, 100), data[-100:])
        self.assertLessEqual(b.status()["received"], PAGE)
        for _ in range(55):
            offset = rng.randrange(len(data) - 600)
            blob = rng.randbytes(379)
            b.write(ino, offset, blob)
            data[offset:offset + len(blob)] = blob
        b.setattr(ino, size=PAGE * 3 + 601)
        del data[PAGE * 3 + 601:]
        b.setattr(ino, size=8 * PAGE)
        data.extend(bytes(8 * PAGE - len(data)))
        b.write(ino, PAGE * 6 + 37, b"end")
        data[PAGE * 6 + 37 : PAGE * 6 + 40] = b"end"
        self.assertEqual(b.read(ino, 0, 8 * PAGE), data)
        b.synchronize()
        a.synchronize()
        self.assertEqual(a.read(a.lookup(1, "scene.blend"), 0, 8 * PAGE), data)

    def test_stale_handle_cannot_write_through_a_replacement(self):
        a, b = self.left, self.right
        first = self.create(a, "draft", b"first")
        b.synchronize()
        b.write(b.lookup(1, "draft"), 0, b"other")
        self.assertTrue(b.synchronize())
        a.synchronize()
        with self.assertRaises(OSError) as stale:
            a.write(first, 0, b"stale")
        self.assertEqual(stale.exception.errno, errno.ESTALE)
        fresh = a.lookup(1, "draft")
        self.assertNotEqual(first, fresh)
        self.assertEqual(a.read(fresh, 0, 8), b"other")

    def test_retargeted_conflict_never_mixes_source_and_destination_bytes(self):
        a, b = self.left, self.right
        source = b"a" * (PAGE + 7)
        first = self.create(a, "draft", source)
        b.refresh()
        a.write(first, 0, b"X")
        b.write(b.lookup(1, "draft"), 0, b"b" * len(source))
        self.assertTrue(b.synchronize())
        a.refresh()
        name, ino = next((n, i) for n, i in a.readdir(1) if n != "draft")
        self.assertEqual(first, ino)
        a.rename(1, name, 1, "draft")
        wanted = b"X" + source[1:]
        self.assertEqual(a.read(ino, 0, len(source)), wanted)
        # The original pin and dirty page survive a restart. So must the
        # distinction between source bytes and the new destination's CAS.
        a.close()
        resumed = self.connect("left")
        self.assertTrue(resumed.synchronize())
        b.refresh()
        self.assertEqual(b.read(b.lookup(1, "draft"), 0, len(source)), wanted)

    def test_late_head_reply_cannot_undo_confirmed_local_mkdir(self):
        fs = self.left
        original = fs.remote.head

        def late_head(ref):
            result = original(ref)
            fs.create(1, "folder", 0o755, directory=True)
            return result

        with patch.object(fs.remote, "head", late_head):
            fs.refresh()
        self.assertIn("folder", [name for name, _ in fs.readdir(1)])
        self.assertEqual(fs.pin, original("main"))

    def test_small_patch_and_concurrent_remote_chmod(self):
        a, b = self.left, self.right
        source = b"x" * (4 * PAGE)
        ino = self.create(a, "notes.raw", source)
        b.synchronize()
        right = b.lookup(1, "notes.raw")
        # The client may already hold an old page while another writer
        # changes only file permissions. Preserve both changes.
        a.write(ino, PAGE + 123, b"revision")
        b.setattr(right, mode=0o600)
        self.assertTrue(a.synchronize())
        meter = a.api.json("meter")
        self.assertEqual(meter["patch_bytes"], 8)
        b.synchronize()
        right = b.lookup(1, "notes.raw")
        self.assertEqual(b.getattr(right)["mode"], 0o600)
        self.assertEqual(b.read(right, PAGE + 123, 8), b"revision")

    def test_trimmed_patches_preserve_untouched_edges(self):
        rng = random.Random(821)
        for _ in range(1000):
            old = rng.randbytes(rng.randint(1, 4097))
            a, b = sorted(rng.sample(range(len(old) + 1), 2))
            new = old[:a] + rng.randbytes(b - a) + old[b:]
            offset, part = changed_part(PAGE, new, old)
            start = offset - PAGE
            self.assertEqual(old[:start] + part + old[start + len(part):], new)
            self.assertLessEqual(len(part), b - a)

    def test_disjoint_patches_survive_cache_loss(self):
        a = self.left
        # Dirty pages exceed the 4 MiB patch ceiling. Only send the spans
        # this writer changed, even after the foreground cache disappears.
        body = bytearray(b"0" * (40 * PAGE + 31))
        ino = self.create(a, "scene", body)
        for index in range(40):
            pos = index * PAGE + 7
            a.write(ino, pos, b"v")
            body[pos] = ord("v")
        for start, data in [(75, b"abcd"), (74, b"ZW"), (78, b"yx"), (PAGE - 1, b"xy")]:
            a.write(ino, start, data)
            body[start:start + len(data)] = data
        a.setattr(ino, mode=0o600, mtime=4711)
        a.fsync(ino)
        a.close()
        fresh = self.connect("left")
        before = fresh.api.json("meter")
        self.assertTrue(fresh.synchronize())
        after = fresh.api.json("meter")
        self.assertEqual(after["upload_bytes"] - before["upload_bytes"], 48)
        self.assertEqual(after["patch_bytes"], 48)
        self.assertEqual(after["file_bytes"], before["file_bytes"])
        self.assertFalse(fresh.journal.db.execute("SELECT 1 FROM write_ranges").fetchall())
        self.right.refresh()
        ino = self.right.lookup(1, "scene")
        self.assertEqual(self.right.getattr(ino)["mode"], 0o600)
        for offset in range(0, len(body), 1 << 20):
            self.assertEqual(self.right.read(ino, offset, 1 << 20), body[offset:offset + (1 << 20)])

    def test_optional_range_hints_never_replace_the_journal(self):
        a = self.left
        for case in ("legacy", "missing", "corrupt", "stale", "valid", "overflow"):
            with self.subTest(case=case):
                original = bytearray(b"x" * (2 * PAGE + 8))
                ino = self.create(a, case, original)
                a.write(ino, 101, b"a")
                original[101] = ord("a")
                db = a.journal.db
                with db:
                    if case != "overflow":
                        # Reconstruct the pre-extent format, including its optional
                        # hint. A sparse writer no longer populates these tables.
                        edit = a.nodes[ino].edit
                        fields = vars(edit).copy()
                        del fields["sparse"], fields["truncate_version"]
                        db.execute("UPDATE edits SET metadata=? WHERE file=?",
                                   (json.dumps(fields), edit.key))
                        db.execute("DELETE FROM extents WHERE file=?", (edit.key,))
                        db.execute("INSERT INTO pieces VALUES (?,?,?)", (edit.key, 0, original[:PAGE]))
                        spans = [[1, 101, 102]]
                        identity = [edit.key, edit.source_content, edit.original, edit.version, spans]
                        digest = hashlib.sha256(astra.encode(identity)).digest()
                        db.execute("INSERT INTO write_ranges VALUES (?,?,?)",
                                   (edit.key, astra.encode(spans), digest))
                    if case == "legacy":
                        db.execute("DROP TABLE write_ranges")
                    elif case == "missing":
                        db.execute("DELETE FROM write_ranges")
                    elif case == "corrupt":
                        db.execute("UPDATE write_ranges SET spans=?", (b"not JSON",))
                    elif case == "stale":
                        db.execute("UPDATE write_ranges SET spans=?", (b"[[1,200,201]]",))
                if case == "overflow":
                    for n in reversed(range(256)):
                        a.write(ino, 200 + n, b"b")
                        original[200 + n] = ord("b")
                    self.assertFalse(db.execute("SELECT 1 FROM write_ranges").fetchall())
                    self.assertEqual(db.execute("SELECT count(*) FROM extents").fetchone(), (2,))
                a.close()
                a = self.connect("left")
                ino = a.lookup(1, case)
                if case != "overflow":
                    with a.journal.freeze(a.upload_pages, a.nodes[ino].edit) as snapshot:
                        expected = [(101, b"a")] if case == "valid" else [(0, original[:PAGE])]
                        self.assertEqual(list(snapshot.patch_parts()), expected)
                a.write(ino, PAGE + 3, b"z")
                original[PAGE + 3] = ord("z")
                self.assertTrue(a.synchronize(force=True))
                self.right.refresh()
                path = self.right.lookup(1, case)
                self.assertEqual(self.right.read(path, 0, len(original)), original)

    def test_range_write_rollback_keeps_previous_generation(self):
        a = self.left
        ino = self.create(a, "asset", b"abcdef")
        a.write(ino, 2, b"X")
        a.journal.db.execute("""
            CREATE TEMP TRIGGER reject_span BEFORE INSERT ON extents
            BEGIN SELECT RAISE(ABORT, 'write fault'); END
        """)
        with self.assertRaises(OSError):
            a.write(ino, 3, b"Z")
        self.assertEqual(a.read(ino, 0, 6), b"abXdef")
        a.close()
        fresh = self.connect("left")
        self.assertTrue(fresh.synchronize(force=True))
        self.right.refresh()
        self.assertEqual(self.right.read(self.right.lookup(1, "asset"), 0, 6), b"abXdef")

    def test_range_then_truncate_and_regrow_zeroes_the_gap(self):
        a = self.left
        ino = self.create(a, "take", b"x" * (2 * PAGE))
        a.write(ino, PAGE + 20, b"discard")
        a.setattr(ino, size=41)
        a.setattr(ino, size=2 * PAGE)
        a.write(ino, PAGE + 4, b"keep")
        a.close()
        restart = self.connect("left")
        self.assertTrue(restart.synchronize(force=True))
        self.right.refresh()
        actual = self.right.read(self.right.lookup(1, "take"), 0, 2 * PAGE)
        self.assertEqual(actual, b"x" * 41 + bytes(PAGE + 4 - 41) + b"keep" + bytes(PAGE - 8))

    def test_tags_do_not_survive_remote_deletion(self):
        a, b = self.left, self.right
        self.create(a, "clip", b"video")
        metadata = a.create(1, "._clip", 0o600)
        a.write(metadata, 0, b"local only")
        b.synchronize()
        self.assertEqual([name for name, _ in b.readdir(1)], ["clip"])
        b.remove(1, "clip")
        a.synchronize()
        self.assertEqual(a.readdir(1), [])

    def test_idle_socket_and_transient_read_failure(self):
        fs = self.left
        ino = self.create(fs, "notes", b"v" * (PAGE + 5))
        fs.api.last_request = -100
        with patch.object(fs.api, "close", wraps=fs.api.close) as close:
            self.assertEqual(fs.read(ino, 0, 1), b"v")
            close.assert_called_once()
        with patch.object(fs.api.conn, "getresponse", side_effect=TimeoutError()) as stalled:
            with self.assertRaises(OSError) as fault:
                fs.read(ino, PAGE, 1)
            self.assertEqual(errno.ENETDOWN, fault.exception.errno)
            self.assertEqual(stalled.call_count, 1)
            self.assertLessEqual(fs.api.conn.timeout, 10)
            self.assertEqual(fs.read(ino, 0, 1), b"v")
            fs.write(ino, 5, b"offline")
            self.assertEqual(fs.read(ino, 5, 7), b"offline")
        self.assertEqual(fs.read(ino, PAGE, 1), b"v")
        self.assertTrue(fs.synchronize(force=True))

    def test_release_space_only_after_pending_saves_are_safe(self):
        fs = self.left
        folder = fs.journal.folder
        def storage():
            return sum(p.stat().st_size for p in folder.iterdir() if p.is_file())

        data = random.Random(61).randbytes(3 << 20)
        self.create(fs, "large", data, publish=False)
        self.create(fs, "kept", b"resume me", publish=False)
        self.assertGreater(storage(), len(data))
        self.assertTrue(fs.synchronize(force=True))
        fs.close()
        resumed = self.connect("left")
        self.assertEqual(resumed.status()["pending"], 1)
        for name, content in [("large", data), ("kept", b"resume me")]:
            self.assertEqual(resumed.read(resumed.lookup(1, name), 0, 20), content[:20])
        self.assertTrue(resumed.synchronize(force=True))
        self.assertLess(storage(), 256 << 10)
        self.assertFalse(resumed.status()["pending"])

    def test_private_mount_and_read_only_grant(self):
        a = self.left
        before = a.pin
        ino = a.create(1, ".DS_Store", 0o600)
        a.write(ino, 0, b"Finder")
        self.assertFalse(a.synchronize())
        self.assertEqual(a.pin, before)
        self.assertEqual(self.right.readdir(1), [])
        self.assertEqual(a.lookup(1, ".."), 1)
        with self.assertRaises(OSError):
            a.create(1, "../escape", 0o600)
        with self.assertRaises(OSError):
            a.create(1, "", 0o600)
        viewer = self.connect("viewer", role="viewer")
        self.assertFalse(viewer.writable)
        with self.assertRaises(OSError):
            viewer.create(1, "unsafe", 0o600)
        with self.assertRaises(OSError):
            self.connect("left")


if __name__ == "__main__":
    unittest.main(verbosity=2)
