"""Exercise the pinned Blood reader and its Python adapter without a FUSE device."""

import concurrent.futures
import errno
import hashlib
import json
import os
import signal
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from bridges import mount
from reference.driftfs.layout import key

BINARY = Path(os.getenv("DRIFT_BIN", ROOT / "drift")).resolve()
FRAME = 128 << 10
MAX = 1 << 20
REQUEST = struct.Struct("<QQQ")


class StreamTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.src = self.root / "src"
        self.src.mkdir()
        self.store = self.root / "store"
        self.engine = mount.Engine(BINARY, self.store)
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("DRIFT_CACHE", None)

    def push(self, **files):
        for name, data in files.items():
            (self.src / name).write_bytes(data)
        self.base = self.engine.run("push", self.src).decode().strip()
        self.index = json.loads(self.engine.run("index", self.base))
        self.names = list(self.index)

    def view(self, **options):
        view = mount.Snapshot(self.engine, "main", **options)
        self.addCleanup(view.close)
        return view

    def raw(self, requests, *, dense=False, status=0):
        cmd = [*self.engine.command(True), "serve", "main"]
        if dense:
            cmd.append("--prefetch-packs")
        p = subprocess.run(cmd, check=False, input=requests, capture_output=True, timeout=10)
        self.assertEqual(p.returncode, status, p.stderr)
        header = p.stdout[:80]
        magic, commit, size = struct.unpack("<8s64sQ", header)
        self.assertEqual((magic, commit), (b"DRIFT/1\n", self.base.encode()))
        entries = json.loads(p.stdout[80 : 80 + size])
        self.assertEqual(entries, self.index)
        self.assertEqual(list(entries), self.names)
        stats = json.loads(p.stderr.splitlines()[-1]) if not status else None
        return p.stdout[80 + size :], stats

    def test_pinned_ranges_across_frames_chunks_and_requests(self):
        name = "--help\n\t子"
        data = hashlib.shake_256(b"stream").digest(3 * MAX)
        self.push(**{name: data, "empty": b"", "a": b"0123", "z": b"xyz"})
        boundary = self.index[name]["chunks"][0][1]
        self.assertLess(boundary, len(data))
        view = self.view()
        child = view.reader.process
        self.assertEqual(view.read(name, 0, MAX), data[:MAX])
        (self.src / name).write_bytes(b"new branch data")
        self.engine.run("push", self.src, "--base", self.base)
        self.assertEqual(self.engine.run("cat", "--", "main", name), b"new branch data")
        self.assertEqual(self.view().read(name, 0, MAX), b"new branch data")
        self.assertEqual(view.read("empty", 0, 1), b"")
        ranges = [
            (0, 0),
            (0, 1),
            (FRAME - 3, 11),
            (boundary - 1, 4),
            (7, 2 * MAX + 20),
            (len(data) - 7, 16),
            (len(data), 1),
            (2**64, 100),
        ]
        with concurrent.futures.ThreadPoolExecutor(4) as pool:
            tasks = [pool.submit(view.read, name, start, n) for start, n in ranges]
            for (start, n), task in zip(ranges, tasks):
                self.assertEqual(task.result(), data[start : start + n])
        for offset, length in [(-1, 1), (1, -1)]:
            with self.assertRaises(OSError) as error:
                view.read(name, offset, length)
            self.assertEqual(error.exception.errno, errno.EINVAL)
        self.assertIs(view.reader.process, child)
        view.close()
        self.assertEqual(child.returncode, 0)
        self.assertTrue(child.stdin.closed and child.stdout.closed)
        with self.assertRaises(OSError) as error:
            view.read(name, 0, 1)
        self.assertEqual(error.exception.errno, errno.EBADF)

    def test_overlapping_small_and_large_reads_share_verified_frames(self):
        data = b"".join(bytes([i]) * FRAME for i in range(32))
        self.push(asset=data)
        self.assertEqual(len(self.index["asset"]["chunks"]), 1)
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                view = self.view(legacy_reader=legacy)
                with patch.object(view, "_fetch", wraps=view._fetch) as fetch:
                    self.assertEqual(view.read("asset", 5 * FRAME + 7, 1), b"\x05")
                    self.assertEqual(view.read("asset", 37, 2 * MAX), data[37 : 37 + 2 * MAX])
                    # One cached hole, a full batch, and a short final batch.
                    spans = [call.args[1:] for call in fetch.call_args_list]
                    self.assertEqual(
                        spans,
                        [
                            (5 * FRAME, FRAME),
                            (0, 5 * FRAME),
                            (6 * FRAME, MAX),
                            (14 * FRAME, 3 * FRAME),
                        ],
                    )
                    fetch.reset_mock()
                    self.assertEqual(view.read("asset", 0, 17 * FRAME), data[: 17 * FRAME])
                    self.assertEqual(view.read("asset", FRAME - 1, 2), b"\x00\x01")
                    fetch.assert_not_called()
                view.close()
                self.assertFalse(view._frames.blocks)

    def test_shared_frames_are_scoped_and_admitted_only_after_all_slices_match(self):
        data = hashlib.shake_256(b"frame admission").digest(8 * FRAME)
        self.push(asset=data)
        cache = mount.VerifiedFrames()
        view = self.view(frames=cache)
        with patch.object(view, "_fetch", return_value=data[:FRAME] + bytes(FRAME)):
            with self.assertRaisesRegex(OSError, "frame does not match"):
                view.read("asset", 0, 2 * FRAME)
        self.assertFalse(cache.blocks)
        self.assertEqual(view.read("asset", 0, FRAME), data[:FRAME])
        view.close()
        second = self.view(frames=cache)
        with patch.object(second, "_fetch", side_effect=AssertionError("unnecessary GET")):
            self.assertEqual(second.read("asset", 0, FRAME), data[:FRAME])
        isolated = self.view(frames=mount.VerifiedFrames())
        with patch.object(isolated, "_fetch", wraps=isolated._fetch) as fetch:
            self.assertEqual(isolated.read("asset", 0, FRAME), data[:FRAME])
            fetch.assert_called_once()

    def test_frame_budget_eviction_and_short_final_frame(self):
        data = b"".join(bytes([i]) * FRAME for i in range(8)) + b"x" * 257
        self.push(asset=data)
        view = self.view()
        with (
            patch.object(mount, "MAX_FRAMES", 8),
            patch.object(view, "_fetch", wraps=view._fetch) as fetch,
        ):
            self.assertEqual(view.read("asset", 0, MAX), data[:MAX])
            # Avoid the native whole-chunk threshold on an incomplete chunk.
            for call in fetch.call_args_list:
                self.assertLess(call.args[2], len(data) // 2)
            self.assertEqual(view.read("asset", 0, 1), b"\x00")
            self.assertEqual(view.read("asset", MAX, FRAME), b"x" * 257)
            self.assertEqual(len(view._frames.blocks), 8)
            self.assertLessEqual(sum(map(len, view._frames.blocks.values())), MAX)
            fetch.reset_mock()
            self.assertEqual(view.read("asset", 0, 1), b"\x00")
            self.assertEqual(view.read("asset", FRAME, 1), b"\x01")
            fetch.assert_called_once_with("asset", FRAME, FRAME)

    def test_only_continuous_full_pages_batch_after_two_misses(self):
        data = b"".join(bytes([i]) * FRAME for i in range(32))
        other = b"".join(bytes([i + 72]) * FRAME for i in range(32))
        self.push(asset=data, other=other)
        self.assertEqual(len(self.index["asset"]["chunks"]), 1)
        self.engine.stream_reads = True
        view = self.view()
        with patch.object(view, "_fetch", wraps=view._fetch) as fetch:
            for i in range(16):
                pos = i * FRAME
                self.assertEqual(view.read("asset", pos, FRAME), data[pos:pos + FRAME])
            self.assertEqual([c.args[1:] for c in fetch.call_args_list], [
                (0, FRAME), (FRAME, FRAME), (2 * FRAME, 6 * FRAME), (MAX, MAX),
            ])
            # A seek or short probe resets this path. A new path starts on demand.
            for name, at, n in [("asset", 20, FRAME), ("asset", 21, FRAME),
                                ("asset", 22, 4096), ("asset", 23, FRAME),
                                ("asset", 24, FRAME), ("other", 25, FRAME)]:
                source = data if name == "asset" else other
                pos = at * FRAME
                self.assertEqual(view.read(name, pos, n), source[pos:pos + n])
                self.assertEqual(fetch.call_args.args, (name, pos, FRAME))
        self.engine.stream_reads = False
        ordinary = self.view()
        with patch.object(ordinary, "_fetch", wraps=ordinary._fetch) as fetch:
            for i in range(8):
                ordinary.read("asset", i * FRAME, FRAME)
            self.assertEqual([c.args[2] for c in fetch.call_args_list], [FRAME] * 8)

    def scan_fetches(self, pages):
        # Distinct frames keep verified cache hits from masking read-ahead costs.
        names = sorted({name for name, _ in pages})
        clips = {name: b"".join(bytes([32 * n + i]) * FRAME for i in range(32))
                 for n, name in enumerate(names)}
        self.push(**clips)
        self.engine.stream_reads = True
        view = self.view()
        with patch.object(view, "_fetch", wraps=view._fetch) as fetch:
            for name, page in pages:
                pos = page * FRAME
                self.assertEqual(view.read(name, pos, FRAME), clips[name][pos:pos + FRAME])
        return [call.args for call in fetch.call_args_list]

    def test_interleaved_scans_batch_each_clip(self):
        calls = self.scan_fetches([(name, i) for i in range(8) for name in ("a", "b")])
        batches = [(0, FRAME), (FRAME, FRAME), (2 * FRAME, 6 * FRAME)]
        self.assertEqual(calls, [(name, pos, size) for pos, size in batches for name in ("a", "b")])

    def test_three_page_seek_and_rewind_stay_on_demand(self):
        # The third page lands on a MiB boundary. Then rewind to byte zero.
        pages = [20, 6, 7, 8, 0, 1, 2]
        calls = self.scan_fetches([("a", i) for i in pages])
        self.assertEqual(calls, [("a", i * FRAME, FRAME) for i in pages])

    def test_scan_eviction_restarts_only_the_least_recent_clip(self):
        # Touch a again before c displaces b. Only a should batch its third page.
        with patch.object(mount, "MAX_SCANS", 2):
            calls = self.scan_fetches([
                ("a", 0), ("b", 0), ("b", 1), ("a", 1), ("c", 0), ("a", 2), ("b", 2),
            ])
        self.assertEqual([size for _, _, size in calls], [FRAME] * 5 + [6 * FRAME, FRAME])

    def test_contiguous_scan_with_unaligned_chunk_boundaries(self):
        data = hashlib.shake_256(b"long native stream").digest(4 * MAX)
        self.push(asset=data)
        self.assertTrue(any(c[1] % FRAME for c in self.index["asset"]["chunks"][:-1]))
        costs = []
        for stream in (False, True):
            self.engine.stream_reads = stream
            view = self.view()
            with patch.object(view, "_fetch", wraps=view._fetch) as fetch:
                for pos in range(0, len(data), FRAME):
                    self.assertEqual(view.read("asset", pos, FRAME), data[pos:pos + FRAME])
                sizes = [c.args[2] for c in fetch.call_args_list]
                self.assertEqual(sum(sizes), len(data))
                self.assertLessEqual(max(sizes), MAX)
                costs.append(len(sizes))
        self.assertLess(costs[1], costs[0])

    def test_dense_pack_reuse_and_sparse_large_asset(self):
        files = {f"h{i:03}.h": bytes([i]) * 128 for i in range(32)}
        self.push(**files, large=bytes(5 * MAX))
        _, startup = self.raw(b"")
        requests = b"".join(REQUEST.pack(self.names.index(k), 0, 128) for k in files)
        expected = b"".join(struct.pack("<Q", 128) + data for data in files.values())
        for dense in (False, True):
            body, stats = self.raw(requests, dense=dense)
            self.assertEqual(body, expected)
            self.assertEqual(stats["gets"] - startup["gets"], 1 if dense else len(files))
            self.assertEqual(stats["get_bytes"] - startup["get_bytes"], 128 * len(files))
            body, sparse = self.raw(REQUEST.pack(self.names.index("large"), 17, 8), dense=dense)
            self.assertEqual(body, struct.pack("<Q", 8) + bytes(8))
            self.assertEqual(sparse["get_bytes"] - startup["get_bytes"], FRAME)

    def test_corrupt_second_frame_discards_entire_reply_then_resumes(self):
        data = hashlib.shake_256(b"stream").digest(700000)
        self.push(asset=data, tail=b"tail")
        loc = self.index["asset"]["chunks"][0]
        pack = self.store / key("packs", loc[2])
        original = pack.read_bytes()
        corrupt = bytearray(original)
        corrupt[loc[3] + FRAME] ^= 1
        pack.write_bytes(corrupt)
        row = self.names.index("asset")
        failed = REQUEST.pack(row, FRAME - 4, 8)
        good = REQUEST.pack(row, 0, 7)
        body, _ = self.raw(failed + good)
        self.assertEqual(body, struct.pack("<QQ", 0, 7) + data[:7])
        sparse = self.view()
        with self.assertRaises(OSError):
            sparse.read("asset", 0, FRAME + 1)
        self.assertFalse(sparse._frames.blocks)
        view = self.view(prefetch_packs=True)
        child = view.reader.process
        with self.assertRaises(OSError) as error:
            view.read("asset", 0, 3)
        self.assertEqual(error.exception.errno, errno.EIO)
        pack.write_bytes(original)
        self.assertEqual(sparse.read("asset", 0, FRAME + 1), data[: FRAME + 1])
        self.assertEqual(view.read("asset", 0, 3), data[:3])
        self.assertIs(view.reader.process, child)

    def test_native_batches_skip_disk_hits_and_repair_only_damaged_frames(self):
        data = b"".join(bytes([i]) * FRAME for i in range(32))
        self.push(asset=data)
        row = self.names.index("asset")
        cache = self.root / "cache"
        os.environ["DRIFT_CACHE"] = str(cache)
        self.raw(b"")  # Warm metadata only. Each raw call opens a fresh reader.
        _, idle = self.raw(b"")  # The mutable branch head is never cached.

        def read(offset, length, gets, size):
            reply, stats = self.raw(REQUEST.pack(row, offset, length))
            self.assertEqual(reply, struct.pack("<Q", length) + data[offset : offset + length])
            self.assertEqual(stats["gets"] - idle["gets"], gets)
            self.assertEqual(stats["get_bytes"] - idle["get_bytes"], size)

        read(3 * FRAME + 1, 1, 1, FRAME)
        read(7, MAX - 8, 2, MAX - FRAME)
        read(0, MAX, 0, 0)
        damaged = next(cache.rglob(self.index["asset"]["chunks"][0][5][3]))
        damaged.write_bytes(b"?" * FRAME)
        read(0, MAX, 1, FRAME)
        self.assertEqual(damaged.read_bytes(), data[3 * FRAME : 4 * FRAME])

    def test_native_batch_reuses_duplicate_frame_in_same_request(self):
        data = b"".join(bytes([i % 4]) * FRAME for i in range(32))
        self.push(asset=data)
        _, idle = self.raw(b"")
        reply, stats = self.raw(REQUEST.pack(self.names.index("asset"), 0, MAX))
        self.assertEqual(reply, struct.pack("<Q", MAX) + data[:MAX])
        self.assertEqual(stats["gets"] - idle["gets"], 1)
        self.assertEqual(stats["get_bytes"] - idle["get_bytes"], 4 * FRAME)

    def test_invalid_and_partial_requests_exit_without_data(self):
        self.push(file=bytes(MAX + 5))
        for request in [
            b"bad",
            REQUEST.pack(0, 0, 1),
            REQUEST.pack(2**64 - 1, 0, 1),
            REQUEST.pack(1, 0, 0),
            REQUEST.pack(1, 0, MAX + 1),
            REQUEST.pack(1, MAX, 6),
            REQUEST.pack(1, 2**64 - 1, 2),
        ]:
            with self.subTest(request=request):
                self.assertEqual(self.raw(request, status=1)[0], b"")

    def test_stalled_reader_is_reaped_then_reopens_the_exact_id(self):
        self.push(file=b"old")
        view = self.view()
        child = view.reader.process
        (self.src / "file").write_bytes(b"new")
        self.engine.run("push", self.src, "--base", self.base)
        child.send_signal(signal.SIGSTOP)
        view.reader.timeout = 0.2
        with self.assertRaises(OSError) as error:
            view.read("file", 0, 3)
        self.assertEqual(error.exception.errno, errno.EIO)
        self.assertEqual(child.returncode, -signal.SIGKILL)
        self.assertTrue(child.stdin.closed and child.stdout.closed)
        self.assertEqual(view.read("file", 0, 3), b"old")
        self.assertEqual(view.reader.id, self.base)
        self.assertIsNot(view.reader.process, child)

    def test_broken_and_oversized_response_never_reach_the_caller(self):
        self.push(file=b"abc")
        encoded = json.dumps(self.index).encode()
        hello = struct.pack("<8s64sQ", b"DRIFT/1\n", self.base.encode(), len(encoded)) + encoded
        script = self.root / "faulty-reader"
        for data in [struct.pack("<Q", 3) + b"ab", struct.pack("<Q", 2**64 - 1)]:
            script.write_text(
                "#!/usr/bin/env python3\nimport os\n"
                f"os.write(1, {hello!r})\n"
                "os.read(0, 24)\n"
                f"os.write(1, {data!r})\n"
            )
            script.chmod(0o700)
            self.engine = mount.Engine(script, self.store)
            view = self.view(timeout=5)
            child = view.reader.process
            with self.assertRaises(OSError) as error:
                view.read("file", 0, 3)
            self.assertEqual(error.exception.errno, errno.EIO)
            self.assertIsNone(view.reader.process)
            self.assertIsNotNone(child.returncode)
            self.assertTrue(child.stdin.closed and child.stdout.closed)

    def test_exited_group_eperm_preserves_read_error_and_reconnects(self):
        self.push(file=b"abc")
        view = self.view(timeout=5)
        child = view.reader.process
        child.kill()
        child.wait(timeout=5)
        # Darwin can reject the group signal before a nonblocking poll
        # observes the exit. Reproduce that ordering on Linux as well.
        denied = PermissionError(errno.EPERM, "reader group already exited")
        with (
            patch.object(os, "killpg", side_effect=denied),
            patch.object(child, "poll", return_value=None),
            self.assertRaises(OSError) as error,
        ):
            view.read("file", 0, 3)
        self.assertEqual(error.exception.errno, errno.EIO)
        self.assertIsInstance(error.exception.__cause__, BrokenPipeError)
        self.assertTrue(child.stdin.closed and child.stdout.closed)
        self.assertIsNone(view.reader.process)
        self.assertEqual(view.read("file", 0, 3), b"abc")
        self.assertEqual(view.reader.id, self.base)

    def test_live_reader_eperm_is_reported(self):
        self.push(file=b"abc")
        view = self.view(timeout=5)
        child = view.reader.process
        denied = PermissionError(errno.EPERM, "signal denied")
        with patch.object(os, "killpg", side_effect=denied):
            with self.assertRaises(PermissionError):
                view.reader.abort()
        self.assertIsNotNone(child.returncode)
        self.assertTrue(child.stdin.closed and child.stdout.closed)

    def s3_worker(self):
        # Use the real S3 worker framing with a directory in place of the SDK.
        self.push(one=b"alpha", two=b"beta")
        bridge = self.root / "worker.py"
        pids = self.root / "pids"
        bridge.write_text(
            "import os, sys\n"
            f"sys.path.insert(0, {str(ROOT / 'store')!r})\n"
            "import s3_bridge\n"
            "from driftfs.store import LocalStore\n"
            f"with open({str(pids)!r}, 'a') as f: print(os.getpid(), file=f)\n"
            f"s3_bridge.open_store = lambda uri: LocalStore({str(self.store)!r})\n"
            "s3_bridge.serve(sys.argv[1], sys.stdin.buffer, sys.stdout.buffer)\n"
        )
        os.environ["DRIFT_S3_BRIDGE"] = str(bridge)
        self.engine = mount.Engine(BINARY, "s3://drift-test/stream")
        return pids

    def test_one_s3_worker_for_metadata_and_all_reads(self):
        pids = self.s3_worker()
        view = self.view()
        self.assertEqual(view.read("one", 0, 5), b"alpha")
        self.assertEqual(view.read("two", 0, 4), b"beta")
        view.close()
        self.assertEqual(len(pids.read_text().splitlines()), 1)

    def test_dead_worker_fails_one_read_and_reconnects(self):
        pids = self.s3_worker()
        view = self.view(timeout=5)
        child = view.reader.process
        os.kill(int(pids.read_text().strip()), signal.SIGKILL)
        with self.assertRaises(OSError) as error:
            view.read("two", 0, 4)
        self.assertEqual(error.exception.errno, errno.EIO)
        self.assertIsNotNone(child.returncode)
        self.assertTrue(child.stdin.closed and child.stdout.closed)
        self.assertEqual(view.read("two", 0, 4), b"beta")
        self.assertEqual(len(pids.read_text().splitlines()), 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
