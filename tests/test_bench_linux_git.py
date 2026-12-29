"""Exercise the Git benchmark controller without FUSE or a mount."""

import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bench_linux_git as bench


class Controller(unittest.TestCase):
    def test_modes_share_one_pin_and_keep_status_timings_separate(self):
        for trace in (False, True):
            with self.subTest(trace=trace):
                self.check_modes(trace, (*bench.DEFAULT_MODES, "preload"))
                self.check_modes(trace, ("preload", "snapshot"))
                self.check_modes(trace, bench.DEFAULT_MODES)

    def test_fresh_gateway_per_mode_in_either_order(self):
        for trace in (False, True):
            for modes in (("snapshot", "preload"), ("preload", "snapshot"), bench.DEFAULT_MODES):
                with self.subTest(trace=trace, modes=modes):
                    self.check_modes(trace, modes, fresh=True)

    def check_modes(self, trace, modes, fresh=False):
        self.assertEqual(bench.DEFAULT_MODES, ("live", "readonly", "uncached", "snapshot"))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        gateway = bench.lab.Mount()
        gateway.root, gateway.env, gateway.lab = Path(tmp.name), {}, Mock()
        pin = "a" * 64
        gateway.lab.api.head.return_value = pin
        meter = bench.Counter(file_bytes=21, ranges=4, small_batches=3, small_files=7)
        gateway.lab.meter.side_effect = lambda: dict(meter)
        files = {"note": b"test"}

        def sample(count=0, requests=0):
            calls = {"getattr": 2, "http_files": count, "http_requests": requests,
                     "http_ns": count * 2000000}
            output.write_text(json.dumps(dict(cpu=0, calls=calls, opcodes={})))

        output = None
        mode = None

        def git(env, work, *args, meta):
            if args[0] in ("commit", "read-tree"):
                meta.mkdir(exist_ok=True)
                (meta / "index").touch()
            if args[0] == "read-tree":
                meter.update(file_bytes=11, ranges=1)
                sample(1, 1)
            if args[0] == "status":
                count = int(mode != "preload")
                meter.update(file_bytes=count * 4, ranges=count)
                sample(count, count)
            return ""

        def launch(command, **kwargs):
            nonlocal mode, output
            mode, output = command[4:6]
            self.assertEqual("--read-only" in command, mode != "live")
            self.assertEqual("--preload-small" in command, mode == "preload")
            if mode in ("snapshot", "uncached", "preload"):
                self.assertEqual(command[command.index("--pin") + 1], pin)
            else:
                self.assertNotIn("--pin", command)
            count = int(mode == "preload")
            meter.update(file_bytes=4 * count, small_batches=count, small_files=count)
            sample(count, 2 + count)
            ready = dict(writable=mode == "live", commit=pin, branch=None)
            proc = Mock(stdout=io.BytesIO(json.dumps(ready).encode()), returncode=0)
            proc.communicate.return_value = (b"", b"")
            proc.poll.return_value = 0
            return proc

        closed = []

        @contextlib.contextmanager
        def isolated(current, batch_small):
            self.assertIs(current, gateway)
            self.assertEqual(batch_small, "preload" in modes)
            meter.clear()
            yield
            closed.append(mode)

        # Leave a large gap for index setup and markers. Only mount + status count.
        clock = [(i * 1000 + ms) * 1_000_000 for i, mode in enumerate(modes)
                 for ms in (0, 125 if mode == "preload" else 25, 500, 510, 600, 603, 700, 702)]
        with (
            patch.object(bench.lab, "Mount", return_value=gateway),
            patch.object(bench, "isolated_gateway", isolated),
            patch.object(gateway, "setUp") as setup,
            patch.object(bench, "verify") as verify,
            patch.object(bench.lab, "fixture", return_value=files),
            patch.object(bench.lab, "git", git),
            patch.object(bench.lab, "drift"),
            patch.object(bench.lab, "run"),
            patch.object(bench.subprocess, "Popen", launch),
            patch("test_astra_mount.select.select", return_value=([1], [], [])),
            patch.object(bench.lab.live, "mounted", side_effect=[True, False, False] * len(modes)),
            patch.object(bench.time, "perf_counter_ns", side_effect=clock),
        ):
            rows = list(bench.trial(modes, trace, fresh_gateway=fresh))
        self.assertEqual(closed, list(modes) if fresh else [])
        self.assertEqual([row["mode"] for row in rows[::3]], list(modes))
        setup.assert_called_once_with(batch_small="preload" in modes)
        self.assertEqual(verify.call_count, len(modes))
        gateway.lab.api.head.assert_called_once_with("shots")
        counters = {"requests", *bench.COUNTERS}
        if trace:
            counters.update(("http_ms", "http_requests"))
        fields = {"mode", "step", "ms", "daemon_cpu_ms", *counters}
        if trace:
            fields.update(("callbacks", "opcodes"))
        startup = {"mount_ms", "first_total_ms"} | {"mount_" + key for key in counters}
        if fresh:
            fields.add("fresh_gateway")
            startup.update("index_" + key for key in counters)
            startup.update(("first_total_file_bytes", "first_total_requests"))
            if trace:
                startup.add("first_total_http_requests")
        for mode in modes:
            first, repeat, again = [row for row in rows if row["mode"] == mode]
            mount_ms = 125 if mode == "preload" else 25
            self.assertEqual((first["mount_ms"], first["first_total_ms"]), (mount_ms, mount_ms + 10))
            self.assertEqual([row["ms"] for row in (first, repeat, again)], [10, 3, 2])
            self.assertEqual(set(first), fields | startup)
            if fresh:
                self.assertTrue(all(row["fresh_gateway"] for row in (first, repeat, again)))
                self.assertEqual((first["index_file_bytes"], first["index_requests"]), (11, 1))
                self.assertEqual((first["first_total_file_bytes"], first["first_total_requests"]), (4, 1))
                if trace:
                    self.assertEqual((first["index_http_requests"], first["first_total_http_requests"]),
                                     (1, 3))
            preload = int(mode == "preload")
            self.assertEqual(first["mount_file_bytes"], 4 * preload)
            self.assertEqual(first["mount_ranges"], 0)
            for key in ("requests", "small_batches", "small_files"):
                self.assertEqual(first["mount_" + key], preload)
            for row in (first, repeat, again):
                self.assertEqual((row["requests"], row["ranges"], row["file_bytes"]),
                                 (1 - preload, 1 - preload, 4 * (1 - preload)))
                self.assertEqual((row["small_batches"], row["small_files"]), (0, 0))
                if trace:
                    self.assertEqual((first["mount_http_requests"], first["mount_http_ms"]),
                                     (2 + preload, 2 * preload))
                    self.assertEqual(row["callbacks"], {"getattr": 2})
                    self.assertEqual(row["http_ms"], 2 * (1 - preload))
            for row in (repeat, again):
                self.assertEqual(set(row), fields)

    @unittest.skipUnless(os.getenv("DRIFT_BIN"), "requires native DRIFT_BIN")
    def test_real_preload_traffic_without_mount(self):
        gateway = bench.lab.Mount()
        self.addCleanup(gateway.doCleanups)
        gateway.setUp(batch_small=True)
        root, files = gateway.root, bench.lab.fixture()
        source = root / "source"
        for name, data in files.items():
            path = source / "work" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        pin = bench.lab.drift(bench.lab.environment(root), root, "push", source,
                              "-b", "shots", "--base", gateway.lab.main).strip()
        original = gateway.lab.api
        for fresh in (False, True):
            for mode in ("snapshot", "preload"):
                with self.subTest(fresh=fresh, mode=mode):
                    context = bench.isolated_gateway(gateway, True) if fresh else contextlib.nullcontext()
                    with context:
                        if fresh:
                            self.assertNotEqual(gateway.env["ASTRA_URL"], original.origin)
                            self.assertFalse(any(gateway.lab.meter().values()))
                        self.check_scan(gateway, pin, files, mode)
                    self.assertIs(gateway.lab.api, original)
                    self.assertEqual(gateway.env["ASTRA_URL"], original.origin)
            self.assertEqual(gateway.lab.meter()["small_batches"], 1)

    def check_scan(self, gateway, pin, files, mode):
        root, live = gateway.root, bench.lab.live
        cls = live.PreloadGateway if mode == "preload" else live.astra.Gateway
        before = gateway.lab.meter()
        with contextlib.closing(cls(gateway.env["ASTRA_URL"], root / "tokens/viewer.token")) as api:
            with contextlib.closing(live.FileSystem(api, pin, root / mode, writable=False)) as fs:
                if mode == "preload":
                    api.preload(fs)
                ready = gateway.lab.meter()
                startup = bench.traffic(before, ready)
                for name, data in files.items():
                    self.assertEqual(fs.read(fs.paths["work/" + name], 0, live.PAGE), data)
                scan = bench.traffic(ready, gateway.lab.meter())
        self.assertEqual(startup["small_batches"], int(mode == "preload"))
        self.assertEqual(startup["small_files"], len(files) if mode == "preload" else 0)
        self.assertEqual(startup["file_bytes"] + scan["file_bytes"], sum(map(len, files.values())))
        self.assertEqual((startup["requests"], scan["requests"]),
                         (1, 0) if mode == "preload" else (0, len(files)))

    def test_http_profile_rejects_missing_batch(self):
        sample = {"calls": {"http_requests": 2}}
        with self.assertRaisesRegex(AssertionError, "HTTP count mismatch"):
            bench.http_profile(sample, bench.traffic({}, {"small_batches": 1}))

    def test_checksum_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "note").write_bytes(b"same")
            bench.verify(root, {"note": b"same"})
            with self.assertRaisesRegex(AssertionError, "checksum mismatch"):
                bench.verify(root, {"note": b"size"})

    def test_preload_rejects_branch_before_launch(self):
        with self.assertRaises(bench.lab.live.astra.Error):
            with bench.instrumented(Mock(), "preload", None, False, "shots"):
                self.fail("invalid pin admitted")


if __name__ == "__main__":
    unittest.main()
