"""Exercise the Git benchmark controller without a gateway, FUSE or a mount."""

import contextlib
import io
import json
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
                self.check_modes(trace)

    def check_modes(self, trace):
        self.assertEqual(bench.DEFAULT_MODES, ("live", "readonly", "uncached", "snapshot"))
        modes = (*bench.DEFAULT_MODES, "preload")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        gateway = bench.lab.Mount()
        gateway.root, gateway.env, gateway.lab = Path(tmp.name), {}, Mock()
        pin = "a" * 64
        gateway.lab.api.head.return_value = pin
        gateway.lab.meter.return_value = {}

        def git(env, work, *args, meta):
            if args[0] in ("commit", "read-tree"):
                meta.mkdir(exist_ok=True)
                (meta / "index").touch()
            return ""

        def launch(command, **kwargs):
            mode, output = command[4:6]
            self.assertEqual("--read-only" in command, mode != "live")
            self.assertEqual("--preload-small" in command, mode == "preload")
            if mode in ("snapshot", "uncached", "preload"):
                self.assertEqual(command[command.index("--pin") + 1], pin)
            else:
                self.assertNotIn("--pin", command)
            output.write_text(json.dumps(dict(cpu=0, calls={"getattr": 2}, opcodes={})))
            ready = dict(writable=mode == "live", commit=pin, branch=None)
            proc = Mock(stdout=io.BytesIO(json.dumps(ready).encode()), returncode=0)
            proc.communicate.return_value = (b"", b"")
            proc.poll.return_value = 0
            return proc

        # Leave a large gap for index setup and markers. Only mount + status count.
        clock = [(i * 1000 + ms) * 1_000_000 for i, mode in enumerate(modes)
                 for ms in (0, 125 if mode == "preload" else 25, 500, 510, 600, 603, 700, 702)]
        with (
            patch.object(bench.lab, "sandbox", return_value=contextlib.nullcontext(gateway)),
            patch.object(bench.lab, "fixture", return_value={"note": b"test"}),
            patch.object(bench.lab, "git", git),
            patch.object(bench.lab, "drift"),
            patch.object(bench.lab, "run"),
            patch.object(bench.subprocess, "Popen", launch),
            patch("test_astra_mount.select.select", return_value=([1], [], [])),
            patch.object(bench.lab.live, "mounted", side_effect=[True, False, False] * len(modes)),
            patch.object(bench.time, "perf_counter_ns", side_effect=clock),
        ):
            rows = list(bench.trial(modes, trace))
        gateway.lab.api.head.assert_called_once_with("shots")
        fields = {"mode", "step", "ms", "daemon_cpu_ms", *bench.lab.COUNTERS}
        if trace:
            fields.update(("http_ms", "callbacks", "opcodes"))
        for mode in modes:
            first, repeat, again = [row for row in rows if row["mode"] == mode]
            mount_ms = 125 if mode == "preload" else 25
            self.assertEqual((first["mount_ms"], first["first_total_ms"]), (mount_ms, mount_ms + 10))
            self.assertEqual([row["ms"] for row in (first, repeat, again)], [10, 3, 2])
            self.assertEqual(set(first), fields | {"mount_ms", "first_total_ms"})
            for row in (repeat, again):
                self.assertEqual(set(row), fields)

    def test_preload_rejects_branch_before_launch(self):
        with self.assertRaises(bench.lab.live.astra.Error):
            with bench.instrumented(Mock(), "preload", None, False, "shots"):
                self.fail("invalid pin admitted")


if __name__ == "__main__":
    unittest.main()
