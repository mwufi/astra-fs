"""Black-box checks for Blood's PATCH/1 and PATCH/2 writers against independent v1 fixtures."""

import hashlib
import json
import os
import struct
import subprocess
import sys
import tempfile
import unittest
from bisect import bisect_right
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bridges.cloud.origin import Patch, content_id
from reference.driftfs.cache import digest
from reference.driftfs.layout import FRAME, Packer, encode, key, pages
from reference.driftfs.repo import Repo

BIN = os.getenv("DRIFT_BIN")
MAX = 16 << 20
LIMIT = 4 << 20


def manifest(size, keep, parts=()):
    header = b"PATCH/1\n" + struct.pack("<QQQ", size, keep, len(parts))
    return header + b"".join(struct.pack("<QQ", pos, len(data)) + data for pos, data in parts)


@unittest.skipUnless(BIN, "set DRIFT_BIN to the native executable")
class NativePatch(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = self.root / "store"
        self.repo = Repo(self.store)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("DRIFT_")}

    def seed(self, data, *, repeat=1, pad=b""):
        packer = Packer({}, self.repo.io.put)
        if pad:
            packer.add(pad)
        loc = packer.add(data)
        packer.flush()
        file = dict(
            kind="file", mode=0o640, mtime=1, size=len(data) * repeat, chunks=[loc] * repeat
        )
        rows = {"": dict(kind="dir", mode=0o755, mtime=1), "asset": file, "clone": file}
        return self.repo._finish("main", None, None, rows, "seed").id

    def cli(self, *args, status=0):
        result = subprocess.run(
            [BIN, "--store", self.store, "--stats", *args],
            env=self.env, capture_output=True, timeout=60,
        )
        self.assertEqual(result.returncode, status, (args, result.stderr))
        return result

    def invoke(self, base, data, status=0, target="asset"):
        path = self.root / "manifest"
        path.write_bytes(data)
        return self.cli(
            "patch", "--base", base, "-b", "main", "-m", "edit", "--", target, path,
            status=status,
        )

    def metadata(self, view):
        # Only the branch ref, the descriptor and the target page are needed.
        page = view.ids[bisect_right(view.starts, "asset") - 1]
        return 64 + sum(
            (self.store / key(kind, h)).stat().st_size
            for kind, h in (("commits", view.id), ("pages", page))
        )

    def save(self, base, parts, costs, *, size=None, keep=None):
        old = self.repo.snapshot(base)
        original = old.read("asset")
        size = len(original) if size is None else size
        keep = size if keep is None else keep
        expected = bytearray(original[:keep]) + bytes(size - keep)
        for pos, data in parts:
            expected[pos : pos + len(data)] = data

        result = self.invoke(base, manifest(size, keep, parts))
        reply = json.loads(result.stdout)
        pin = reply.pop("commit")
        view = Repo(self.store).snapshot()
        self.assertEqual(view.id, pin)
        self.assertEqual(view.commit["parents"], [base])
        self.assertEqual(view.commit["message"], "edit")
        self.assertEqual(view.entry("clone"), old.entry("clone"))
        entry = view.entry("asset")
        self.assertGreater(entry["mtime"], 1)
        # The oracle must never repair a missing native write.
        spec = Patch("main", base, "asset", size, "edit", keep, parts)
        with patch.object(self.repo.io, "put"):
            oracle, counters = spec.rewrite(self.repo, old.entry("asset"))
        self.assertEqual(entry, dict(oracle, mtime=entry["mtime"]))
        self.assertEqual(reply, counters)
        read, written, gets, puts = costs
        self.assertEqual(reply, dict(
            patch_read_bytes=read, patch_write_bytes=written,
            patch_pack_gets=gets, patch_pack_puts=puts,
        ))
        stats = json.loads(result.stderr)
        self.assertEqual(stats["cache_hits"], 0)
        self.assertEqual(stats["puts"], 3 + puts)
        self.assertEqual(stats["put_bytes"], self.metadata(view) + written)
        self.assertEqual(stats["gets"], 3 + gets)
        self.assertEqual(stats["get_bytes"], self.metadata(old) + read)

        self.cli("verify", "--history", pin)
        out = self.root / pin
        self.cli("checkout", pin, out)
        self.assertEqual((out / "asset").read_bytes(), expected)
        self.assertEqual((out / "clone").read_bytes(), old.read("clone"))
        self.assertEqual(Repo(self.store).snapshot(base).read("asset"), original)
        return pin

    def test_opt_in_receipt_matches_pinned_file_and_exact_parts(self):
        size = 3 * FRAME
        base = self.seed(b"a" * size)
        rows = self.repo.snapshot(base).entries
        name, message = 'π-"\U0001f319', 'edit\n"\x7f \U0001f319'
        rows[name] = rows.pop("asset")
        base = self.repo.publish("main", base, rows, {}).id
        self.env["DRIFT_PATCH_RECEIPT"] = "1"
        path = self.root / "manifest"
        parts = [(17, b"z" * 4096), (FRAME + 35, b"abc\x00")]
        before = None
        for final, keep, edits in ((size, size, parts), (size, size, parts),
                                   (0, 0, []), (37, 0, [(9, b"new")])):
            path.write_bytes(manifest(final, keep, edits))
            result = self.cli("patch", "--base", base, "-b", "main", "-m", message,
                              "--", name, path)
            self.assertLessEqual(len(result.stdout), 1024)
            reply = json.loads(result.stdout)
            self.assertEqual(reply.keys(), {"report", "receipt"})
            saved = Repo(self.store).snapshot("main")
            self.assertEqual(reply["report"]["commit"], saved.id)
            self.assertEqual(saved.commit["parents"], [base])
            row = saved.entry(name)
            self.assertEqual(row["size"], final)
            content = content_id(row)
            checks = [[pos, len(data), digest(data)] for pos, data in edits]
            binding = [1, "main", base, saved.id, message, name, keep, final,
                       0o640, row["mtime"], content, checks]
            self.assertEqual(reply["receipt"], dict(v=1, mode=0o640, mtime=row["mtime"],
                             content_id=content, binding=digest(encode(binding))))
            stats = json.loads(result.stderr)
            self.assertEqual(stats["gets"], 3 + reply["report"]["patch_pack_gets"])
            if before and final == size:
                self.assertEqual(content, before)
            before, base = content, saved.id
        self.assertEqual(saved.read(name), bytes(9) + b"new" + bytes(25))

    def test_metadata_on_a_two_gib_tail_is_bound_to_one_frame_and_one_commit(self):
        base = self.seed(b"A" * MAX, repeat=128)
        self.env["DRIFT_PATCH_RECEIPT"] = "1"
        size = 2 << 30

        def packet(mode, flag, ns, byte):
            return (struct.pack("<8sQQQQQqQQ", b"PATCH/2\n", size, size, 1, mode, flag, ns,
                                size - 1, 1) + byte)

        for mode, flag, ns in [(0o1000, 1, 0), (0o755, 2, 0), (0o700, 0, 1)]:
            self.reject(base, packet(mode, flag, ns, b"X"))
        for mode, stamp, byte in [(0o600, -(1 << 63), b"B"), (0o755, (1 << 63) - 1, b"C"),
                                  (0, 0, b"D"), (0o700, None, b"E")]:
            result = self.invoke(base, packet(mode, int(stamp is not None), stamp or 0, byte))
            reply = json.loads(result.stdout)
            report = reply["report"]
            saved = Repo(self.store).snapshot("main")
            self.assertEqual(saved.id, report["commit"])
            self.assertEqual(saved.commit["parents"], [base])
            self.assertEqual(saved.read("asset", size - 2, 2), b"A" + byte)
            self.assertEqual(saved.read("clone", size - 2, 2), b"AA")
            row = saved.entry("asset")
            self.assertEqual(row["mode"], mode)
            if stamp is None:
                self.assertGreater(row["mtime"], 0)
            else:
                self.assertEqual(row["mtime"], stamp)
            content = content_id(row)
            binding = [1, "main", base, saved.id, "edit", "asset", size, size, mode, row["mtime"],
                       content, [[size - 1, 1, digest(byte)]]]
            self.assertEqual(reply["receipt"], dict(v=1, mode=mode, mtime=row["mtime"],
                             content_id=content, binding=digest(encode(binding))))
            self.assertEqual((report["patch_read_bytes"], report["patch_write_bytes"]), (FRAME, FRAME))
            base = saved.id

    def test_one_frame_and_one_page_then_cold_seeks(self):
        data = hashlib.shake_256(b"distinct frames").digest(MAX)
        base = self.seed(data)
        rows = self.repo.snapshot(base).entries.copy()
        for i in range(1024):
            rows[f"other-{i:04d}"] = dict(kind="dir", mode=0o755, mtime=0)
        before = self.repo.publish("main", base, rows, {})
        self.assertGreater(len(before.ids), 1)
        pin = self.save(before.id, ((96 * FRAME + 333, b"abcdefghij"),), (FRAME, FRAME, 1, 1))
        self.assertEqual(self.repo.snapshot(pin).ids[1:], before.ids[1:])
        self.env["DRIFT_CACHE"] = str(self.root / "cache")
        self.cli("prefetch", pin, "--metadata")
        # A macOS build without a portable cache installer reopens metadata
        # on each invocation. Measure that separately from the pack payload.
        metadata = json.loads(self.cli("stat", pin, "asset").stderr)["get_bytes"]
        if sys.platform != "darwin":
            self.assertEqual(metadata, 0)
        for j, i in enumerate((1, 44, 102, 1)):
            offset = i * FRAME + 7
            result = self.cli("cat", pin, "asset", "--offset", str(offset), "--length", "1")
            self.assertEqual(result.stdout, data[offset : offset + 1])
            expected = FRAME if j < 3 or metadata else 0
            self.assertEqual(json.loads(result.stderr)["get_bytes"], metadata + expected)

    def test_frame_crossing_and_stale_retry(self):
        base = self.seed(hashlib.shake_256(b"maximum chunk").digest(MAX))
        parts = ((96 * FRAME - 5, b"abcdefghij"),)
        pin = self.save(base, parts, (2 * FRAME, 2 * FRAME, 1, 1))
        self.invoke(base, manifest(MAX, MAX, parts), status=3)
        self.assertEqual(self.repo.head("main")[0], pin)

    def test_cold_journal_after_tail_edit(self):
        base = self.seed(b"B" * MAX)
        pin = self.save(base, ((MAX - 128, b"From-Linux"),), (FRAME, FRAME, 1, 1))
        parts = tuple((i * FRAME + 11, b"Z") for i in range(40))
        self.save(pin, parts, (40 * FRAME, FRAME, 1, 1))

    def test_dense_overwrites_pack_only_changed_runs_and_merge_replays(self):
        n = 8 * FRAME
        data = hashlib.shake_256(b"shared pack").digest(n)
        pad = b"old prefix"
        base = self.seed(data, pad=pad)
        parts = [(i * FRAME + 17, bytes([i]) * 4096) for i in range(n // FRAME)]
        payload = b"".join(block for _, block in parts)
        old = self.repo.snapshot(base).entry("asset")["chunks"][0]
        unchanged = [(i, data[i:i+len(block)]) for i, block in parts]
        self.save(base, unchanged, (n, 0, 1, 0))
        base = self.repo.head("main")[0]
        request = manifest(n, n, parts)
        result = self.invoke(base, request)
        reply = json.loads(result.stdout)
        pin = reply.pop("commit")
        self.assertEqual(reply, dict(
            patch_read_bytes=n, patch_write_bytes=len(payload), patch_pack_gets=1, patch_pack_puts=1,
        ))
        view = Repo(self.store).snapshot()
        self.assertEqual(view.id, pin)
        stats = json.loads(result.stderr)
        self.assertEqual(stats["put_bytes"], self.metadata(view) + len(payload))
        chunks = view.entry("asset")["chunks"]
        self.assertEqual(len(chunks), 3 * len(parts))
        new_pack = hashlib.sha256(payload).hexdigest()
        self.assertEqual(self.repo.origin("packs", new_pack), payload)
        expected = bytearray(data)
        for i, (pos, block) in enumerate(parts):
            expected[pos:pos+len(block)] = block
            left, middle, right = chunks[3*i:3*i+3]
            self.assertEqual(left[1:], [17, old[2], len(pad) + i*FRAME, old[4], []])
            self.assertEqual(middle[1:], [len(block), new_pack, i*len(block), len(payload), []])
            end = pos + len(block)
            self.assertEqual(right[1:], [(i+1)*FRAME-end, old[2], len(pad)+end, old[4], []])
        view.verify()
        self.cli("verify", "--history", pin)
        out = self.root / pin
        self.cli("checkout", pin, out)
        self.assertEqual((out / "asset").read_bytes(), expected)
        self.assertEqual((out / "clone").read_bytes(), data)
        self.assertEqual(Repo(self.store).snapshot(base).read("asset"), data)
        for at, length, gets in ((17, 4096, 1), (0, FRAME, 3)):
            result = self.cli("cat", pin, "asset", "--offset", str(at), "--length", str(length))
            self.assertEqual(result.stdout, expected[at:at+length])
            stats = json.loads(result.stderr)
            self.assertEqual(stats["get_bytes"], self.metadata(view) - 64 + length)
            self.assertEqual(stats["gets"], gets + 2)
        self.invoke(base, request, status=3)
        repeated = json.loads(self.invoke(pin, request).stdout)
        self.assertEqual(repeated["patch_read_bytes"], len(payload))
        self.assertEqual(repeated["patch_pack_gets"], 1)
        self.assertEqual(repeated["patch_write_bytes"], 0)
        self.assertEqual(Repo(self.store).snapshot().entry("asset")["chunks"], chunks)
        # Rewriting the same packed ranges again needs no extra locators.
        different = [(i, bytes([j + 50]) * len(d)) for j, (i, d) in enumerate(parts)]
        updated = json.loads(self.invoke(repeated["commit"], manifest(n, n, different)).stdout)
        self.assertEqual(updated["patch_pack_gets"], 1)
        self.assertEqual(updated["patch_write_bytes"], len(payload))
        latest = Repo(self.store).snapshot()
        self.assertEqual(len(latest.entry("asset")["chunks"]), len(chunks))
        for pos, block in different:
            expected[pos:pos+len(block)] = block
        latest.verify()
        self.assertEqual(latest.read("asset"), expected)
        self.assertEqual(Repo(self.store).snapshot(base).read("asset"), data)

    def test_two_runs_in_one_frame_and_bounded_fragmentation(self):
        data = b"a" * (4 * FRAME)
        base = self.seed(data)
        # Two disjoint writes, a no-op next to a changed run, a frame
        # with three writes that must fall back, and an untouched frame.
        parts = [(17, b"b" * 4096), (FRAME // 2, b"c" * 4096),
                 (FRAME + 32, b"a" * 4096), (FRAME + 16384, b"d" * 4096)]
        parts += [(2 * FRAME + i * 8192, b"e" * 4096) for i in range(3)]
        expected = bytearray(data)
        for at, block in parts:
            expected[at:at+len(block)] = block
        reply = json.loads(self.invoke(base, manifest(len(data), len(data), parts)).stdout)
        self.assertEqual(reply["patch_read_bytes"], 3 * FRAME)
        self.assertEqual(reply["patch_write_bytes"], 3 * 4096 + FRAME)
        self.assertEqual((reply["patch_pack_gets"], reply["patch_pack_puts"]), (1, 1))
        view = Repo(self.store).snapshot()
        self.assertEqual(len(view.entry("asset")["chunks"]), 5 + 3 + 1 + 1)
        view.verify()
        self.assertEqual(view.read("asset"), expected)
        frame = self.cli("cat", view.id, "asset", "--length", str(FRAME))
        self.assertEqual(json.loads(frame.stderr)["gets"], 2 + 5)
        self.assertEqual(frame.stdout, expected[:FRAME])

    def test_dense_parent_at_nonzero_range_offset_and_neighboring_noop(self):
        packer = Packer({}, self.repo.io.put)
        blocks = [b"p" * 4096, b"a" * (2 * FRAME), b"b" * (2 * FRAME)]
        chunks = [packer.add(b) for b in blocks]
        packer.flush()
        data = b"".join(blocks)
        file = dict(kind="file", mode=0o640, mtime=1, size=len(data), chunks=chunks)
        rows = {"": dict(kind="dir", mode=0o755, mtime=1), "asset": file}
        base = self.repo._finish("main", None, None, rows, "seed").id
        parts = [(0, b"!"), (4096, b"c" * 4096), (4096+FRAME, b"d" * 4096),
                 (4096+2*FRAME, b"b" * 4096), (4096+3*FRAME, b"b" * 4096)]
        reply = json.loads(self.invoke(base, manifest(len(data), len(data), parts)).stdout)
        self.assertEqual(reply["patch_read_bytes"], len(data))
        self.assertEqual(reply["patch_pack_gets"], 1)
        self.assertEqual(reply["patch_write_bytes"], 3 * 4096)
        view = Repo(self.store).snapshot()
        self.assertEqual(view.entry("asset")["chunks"][-1], chunks[-1])
        view.verify()
        expected = bytearray(data)
        for at, block in parts:
            expected[at:at+len(block)] = block
        self.assertEqual(view.read("asset"), expected)

    def test_clipping_crosses_frames_and_covers_a_short_tail(self):
        data = b"a" * (3 * FRAME + 8192)
        base = self.seed(data)
        parts = [(FRAME - 2048, b"b" * 4096), (len(data) - 4096, b"c" * 4096)]
        reply = json.loads(self.invoke(base, manifest(len(data), len(data), parts)).stdout)
        self.assertEqual(reply["patch_read_bytes"], 2 * FRAME + 8192)
        self.assertEqual(reply["patch_pack_gets"], 2)
        # Both halves of the crossing are identical and deduplicate.
        self.assertEqual(reply["patch_write_bytes"], 2048 + 4096)
        expected = bytearray(data)
        for at, block in parts:
            expected[at:at+len(block)] = block
        view = Repo(self.store).snapshot()
        view.verify()
        self.assertEqual(view.read("asset"), expected)
        self.assertEqual(len(view.entry("asset")["chunks"]), 7)
        # Edits inside an already-carved side replace that piece as a unit.
        self.save(view.id, [(4096, b"x" * 4096)], (FRAME-2048, FRAME-2048, 1, 1))

    def test_material_overwrite_in_every_frame_checks_both_hash_levels(self):
        n = 3 * FRAME
        base = self.seed(b"a" * n, pad=b"prefix")
        request = manifest(n, n, [(i * FRAME + 17, b"z" * 4096) for i in range(3)])
        for level in ("parent", "frame"):
            rows = self.repo.snapshot(base).entries
            loc = rows["asset"]["chunks"][0]
            if level == "parent":
                loc[0] = "0" * 64
            else:
                loc[5][-1] = "0" * 64
            previous = self.repo.head("main")[0]
            broken = self.repo.publish("main", previous, rows, {})
            self.reject(broken.id, request)

    def test_reused_sides_and_overwritten_bytes_are_both_verified(self):
        base = self.seed(b"a" * (3 * FRAME))
        pack = next((self.store / "packs").glob("*/*"))
        request = manifest(3 * FRAME, 3 * FRAME, [(FRAME + 64, b"z" * 4096)])
        for at in (FRAME, FRAME + 64, 2 * FRAME - 1):
            with pack.open("r+b") as stream:
                stream.seek(at)
                stream.write(b"?")
                stream.flush()
                self.reject(base, request)
                stream.seek(at)
                stream.write(b"a")

    def test_nonzero_pack_offset_noop_truncate_and_regrow(self):
        data = hashlib.shake_256(b"shared pack").digest(6 * FRAME + 11)
        base = self.seed(data, pad=b"pack prefix")
        pos = 2 * FRAME + 5
        pin = self.save(base, ((pos, data[pos : pos + 8]),), (FRAME, 0, 1, 0))
        self.assertEqual(
            self.repo.snapshot(pin).entry("asset")["chunks"],
            self.repo.snapshot(base).entry("asset")["chunks"],
        )
        parts = ((pos - 1, b"abc"), (pos + 9, b"!"))
        pin = self.save(pin, parts, (FRAME, 15, 1, 1), size=pos + 10, keep=pos)
        self.save(pin, (), (0, 0, 0, 0), size=FRAME)

    def reject(self, base, data):
        objects = set(self.store.glob("*/*/*"))
        self.invoke(base, data, status=1)
        self.assertEqual(self.repo.head("main")[0], base)
        self.assertEqual(set(self.store.glob("*/*/*")), objects)

    def test_invalid_or_oversized_input(self):
        n = LIMIT + 1
        base = self.seed(b"A" * n)
        valid = manifest(n, n, ((0, b"x"),))
        for i, data in enumerate((
            b"", b"!" + valid[1:], valid[:31], valid[:-1], valid + b"!",
            manifest(n, n), manifest(n, 0), manifest(n, n + 1), manifest(n + 1, n + 1),
            manifest(n, n, ((0, b""),)), manifest(n, n, ((n - 1, b"xy"),)),
            manifest(n, n, ((0, b"xx"), (1, b"y"))),
            manifest(n, n, tuple((j, b"x") for j in range(257))),
            manifest(n, n, ((0, b"x" * n),)),
            manifest(n, n, (((1 << 64) - 1, b"xx"),)),
        )):
            with self.subTest(case=i):
                self.reject(base, data)

    def test_preflight_rejects_five_maximum_chunks_before_first_flush(self):
        base = self.seed(b"X" * MAX, repeat=5)
        # First edit would fill a 4 MiB pack with distinct changed frames.
        parts = [(0, hashlib.shake_256(b"first").digest(LIMIT - 4))]
        parts.extend((i * MAX, b"Z") for i in range(1, 5))
        self.reject(base, manifest(5 * MAX, 5 * MAX, parts))

    def test_existing_immutable_pack_must_match(self):
        data = b"B" * (6 * FRAME)
        base = self.seed(data)
        expected = b"!" + data[1:FRAME]
        pack = self.store / key("packs", hashlib.sha256(expected).hexdigest())
        pack.parent.mkdir(exist_ok=True)
        pack.write_bytes(b"damaged")
        self.reject(base, manifest(len(data), len(data), ((0, b"!"),)))
        self.assertEqual(pack.read_bytes(), b"damaged")
        self.assertEqual(Repo(self.store).snapshot().read("asset"), data)

    def test_ancestor_in_another_page_must_be_a_directory(self):
        base = self.seed(b"abc")
        rows = self.repo.snapshot(base).entries.copy()
        target = "dir/z"
        rows[target] = rows.pop("asset")
        rows["dir"] = dict(kind="dir", mode=0o755, mtime=0)
        for i in range(1024):
            rows[f"dir/{i:04d}"] = rows["dir"]
        before = self.repo.publish("main", base, rows, {})
        self.assertNotEqual(
            bisect_right(before.starts, "dir"), bisect_right(before.starts, target)
        )
        data = manifest(3, 3, ((1, b"!"),))
        result = self.invoke(before.id, data, target=target)
        self.assertEqual(json.loads(result.stdout)["patch_read_bytes"], 3)
        self.assertEqual(self.repo.snapshot().read(target), b"a!c")

        # Forge a validly hashed but structurally invalid tree at the origin.
        previous, tag = self.repo._start("main", self.repo.head("main")[0])
        rows["dir"] = dict(kind="link", target="clone", mode=0o777, mtime=0)
        index = []
        for ref, payload in pages(rows):
            self.repo.io.put(key("pages", ref[1]), payload)
            index.append(ref)
        malformed = self.repo._commit("main", previous, tag, index, "invalid parent")
        self.invoke(malformed.id, data, status=1, target=target)
        self.assertEqual(self.repo.head("main")[0], malformed.id)

    def test_corrupt_second_frame_despite_warm_cache(self):
        n = 6 * FRAME
        base = self.seed(b"A" * n)
        self.env["DRIFT_CACHE"] = str(self.root / "cache")
        read = ("cat", base, "asset", "--offset", str(FRAME - 1), "--length", "2")
        self.cli(*read)
        self.cli("prefetch", base)
        if sys.platform == "darwin":
            # Provide a warm read fixture even on builds where the Linux
            # procfs-dependent cache installer fails closed. Check the actual
            # native hit below before corrupting the independent origin.
            (cache,) = (self.root / "cache").iterdir()
            view = self.repo.snapshot(base)
            pack_id = view.entry("asset")["chunks"][0][2]
            for kind, h in (("commits", base), ("pages", view.ids[0]), ("packs", pack_id)):
                if not (cache / h).exists():
                    (cache / h).write_bytes(self.repo.origin(kind, h))
        self.assertEqual(json.loads(self.cli(*read).stderr)["gets"], 0)
        pack = next((self.store / "packs").glob("*/*"))
        with pack.open("r+b") as stream:
            stream.seek(FRAME)
            stream.write(b"?")
        self.reject(base, manifest(n, n, ((FRAME - 1, b"xy"),)))


if __name__ == "__main__":
    unittest.main()
