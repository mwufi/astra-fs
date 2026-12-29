"""Offline checks for the FUSE benchmark. These tests never mount anything."""

import contextlib
import copy
import errno
import io
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from xml.etree import ElementTree

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "labs/layer"))
import bench_group_mount as bench
import bench_group_chart as chart
from layer_group import GroupLayer

BINARY = os.getenv("ASTRA_LAYER_BIN")


def simulated():
    """Deterministic reporting input only. No collector can emit these samples."""
    data = dict(schema=1, block=bench.BLOCK, pairs=2, rounds=4, rows=[], faults=[])
    for mode in bench.MODES:
        for layout in bench.LAYOUTS:
            base = bench.fixture(0, 8, layout, 1)[3]
            data["faults"].append(dict(mode=mode, layout=layout, errors=[errno.EIO] * 8,
                                       first=[bench.sha(b) for b in base.values()],
                                       observer=[bench.sha(b) for b in base.values()]))
    for pair, n, layout, mode in bench.schedule(2):
        bodies = bench.fixture(pair, n, layout, 4)[3]
        cost = 100 if mode == "single" else 75
        samples = [[[at + i, at + 20 + i, at + cost + i] for at in range(0, 800, 200)]
                   for i in range(n)]
        data["rows"].append(dict(cell=[pair, n, layout, mode], samples=samples,
                                 batches=[n] * 4, observer=[bench.sha(b) for b in bodies.values()]))
    return data


class Controller(unittest.TestCase):
    def test_equal_guarded_payloads_and_alternating_order(self):
        for count in bench.WRITERS:
            for pair in range(4):
                left = bench.fixture(pair, count, "same", 4)
                right = bench.fixture(pair, count, "distinct", 4)
                for index in (1, 3):
                    self.assertEqual(left[index][1], b"".join(right[index].values()))
            for layout in bench.LAYOUTS:
                order = [item[-1] for item in bench.schedule(4) if item[1:3] == (count, layout)]
                self.assertEqual(order[0:2], order[2:4][::-1])
                self.assertEqual(order[::2].count("single"), 2)

    def test_timing_units_skew_and_tails(self):
        rows = bench.summarize(simulated())
        row = rows[-1]
        self.assertEqual((row["writers"], row["layout"]), (8, "distinct"))
        self.assertEqual(row["paired_ns"], [-100, -100])
        single = row["modes"]["single"]
        for name, value in (("write", 20), ("fsync", 80), ("total", 100), ("window", 107),
                            ("launch", 7), ("finish", 7)):
            self.assertEqual(single[name], dict(median=value, p95=value))
        self.assertEqual(single["active"], 428)
        self.assertEqual(single["batches"], 4)
        self.assertEqual(bench.distribution(range(1, 101)), dict(median=50.5, p95=95))

    def test_chart_counts_and_refuses_incomplete_images(self):
        data = simulated()
        data.update(system=dict(platform="linux"), scripts=bench.programs(), worker=bench.sha(b"test"))
        root = ElementTree.fromstring(chart.render(data))
        labels = [e.text for e in root.iter("{http://www.w3.org/2000/svg}text")]
        self.assertEqual(labels.count("2/2"), 6)
        self.assertEqual(labels.count("Same file"), 3)
        self.assertEqual(labels.count("One each"), 3)
        data["rows"][0]["observer"].clear()
        with self.assertRaisesRegex(ValueError, "stale observer"):
            chart.render(data)

    def test_bad_receipts_and_missing_samples(self):
        baseline = simulated()
        for keys, value in (
            (("faults", 0, "errors"), [0] * 8),
            (("faults", 0, "observer"), ["bad"]),
            (("faults", 0, "first"), ["bad"]),
            (("rows", 1, "observer"), ["bad"]),
            (("rows", 0, "samples", 0, 1), [70, 200, 220]),
            (("rows", 1, "samples"), []),
            (("rows", 0, "batches"), []),
            (("rows", 10, "batches"), [7, 2, 7, 8, 8]),
            (("rows", 1, "cell", 3), "fake"),
            (("rows",), baseline["rows"][:-1]),
            (("pairs",), 3),
        ):
            data = copy.deepcopy(baseline)
            cursor = data
            for key in keys[:-1]:
                cursor = cursor[key]
            cursor[keys[-1]] = value
            with self.subTest(keys=keys), self.assertRaises(ValueError):
                bench.validate(data)

    def test_incomplete_write_or_lost_sync_aborts(self):
        for mode in ("short", "error"):
            class Broken:
                @staticmethod
                def pwrite(fd, data, offset):
                    return 1 if fd == 0 and mode == "short" else len(data)

                @staticmethod
                def fsync(fd):
                    if fd == 0:
                        raise OSError(errno.EIO, "sync failed")

            with self.assertRaises((ValueError, OSError, threading.BrokenBarrierError)):
                bench.measure([0, 1], Broken, bench.fixture(0, 2, "same", 2)[2])

    def test_mock_mount_lifecycle(self):
        # Stand in for the kernel with two private regular files. Never launch
        # fusermount3, a mount process or a real signal in this test.
        for failing in (False, True):
            state = {}
            proc = Mock(pid=123)
            proc.stdout = io.BytesIO(b'{"ready":true,"writable":true,"files":2}\n')
            proc.poll.return_value = None if failing else 0
            proc.wait.return_value = 0
            mode = "group" if failing else "single"

            def start(command, **kwargs):
                self.assertEqual("--group-sync" in command, failing)
                self.assertTrue(kwargs["start_new_session"])
                path = command[command.index("--mountpoint") + 1]
                (path / "volume").touch()
                (path / "file-2").touch()
                state["point"] = path
                state["live"] = True
                return contextlib.nullcontext(proc)

            def stop(command, **kwargs):
                self.assertEqual(command, ["fusermount3", "-uz" if failing else "-u", state["point"]])
                for file in state["point"].iterdir():
                    file.unlink()
                state["live"] = False

            with (
                patch.object(bench.subprocess, "Popen", start),
                patch.object(bench.subprocess, "run", stop),
                patch.object(bench.select, "select", return_value=([proc.stdout], [], [])),
                patch.object(bench.layer_mount, "mounted", side_effect=lambda p: state["live"]),
                patch.object(bench.os, "killpg") as kill,
                self.assertRaisesRegex(ValueError, "test abort") if failing else contextlib.nullcontext(),
                bench.mounted(Path("unused-bin"), Path("unused-root"), [1, 2], mode, False) as session,
            ):
                handles, _ = session
                self.assertEqual(len(set(handles)), 2)
                if failing:
                    raise ValueError("test abort")
            self.assertEqual(kill.call_count, int(failing))
            self.assertFalse(state["point"].exists())
            for fd in handles:
                with self.assertRaises(OSError):
                    os.fstat(fd)

    def test_controller_round_trip_and_source_mismatch(self):
        records = simulated()
        records.update(system=dict(platform="linux"), worker=bench.sha(b"test"), scripts=bench.programs())
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(bench.signal, "signal"),
            patch.object(bench.os, "umask"),
            patch.object(bench, "collect", return_value=records) as collect,
        ):
            output = Path(tmp) / "fixture.json"
            cmd = ["bench", "--output", str(output), "--bin", sys.executable, "--pairs", "2", "--rounds", "4"]
            with patch.object(sys, "argv", cmd), contextlib.redirect_stdout(io.StringIO()) as first:
                bench.main()
            self.assertEqual(json.loads(output.read_bytes()), records)
            cmd = ["bench", "--verify", str(output)]
            with patch.object(sys, "argv", cmd), contextlib.redirect_stdout(io.StringIO()) as second:
                bench.main()
            self.assertEqual(collect.call_count, 1)
            self.assertEqual(first.getvalue(), second.getvalue())
            records["scripts"]["layer_group.py"] = bench.sha(b"changed")
            with self.assertRaisesRegex(ValueError, "revisions"):
                bench.verify_artifact(records)

    def test_controller_refuses_mac_or_missing_opt_in(self):
        with patch.object(bench, "mounted") as launch:
            for system in ("linux", "darwin"):
                with patch.object(sys, "platform", system), patch.dict(os.environ, DRIFT_TEST_FUSE="0"):
                    with self.assertRaises(ValueError):
                        bench.collect(Path(sys.executable), 2, 4)
            launch.assert_not_called()


@contextlib.contextmanager
def callbacks(binary, root, ids, mode, fault):
    # Exercise the real helper and callbacks with no kernel adapter or mount.
    mount = bench.layer_mount
    lock = threading.Lock() if mode == "single" else contextlib.nullcontext()
    client = bench.Layer if mode == "single" else GroupLayer
    with client(binary, root) as layer:
        ops = mount.Operations(layer, mount.register(root))
        handles = [ops.open("/volume" if i == 1 else f"/file-{i}", os.O_RDWR) for i in ids]

        class IO:
            @staticmethod
            def pwrite(handle, body, offset):
                with lock:
                    return ops.write(None, body, offset, handle)

            @staticmethod
            def fsync(handle):
                with lock:
                    if ops.fsync(None, 0, handle) != 0:
                        raise OSError(errno.EIO, "failed callback")

            @staticmethod
            def pread(handle, size, offset):
                with lock:
                    return ops.read(None, size, offset, handle)

        try:
            yield handles, IO
        finally:
            for handle in handles:
                ops.release(None, handle)


@unittest.skipUnless(BINARY, "set ASTRA_LAYER_BIN to run native callback controls")
class Native(unittest.TestCase):
    def test_every_cell_and_failure_probe(self):
        data = dict(schema=1, block=bench.BLOCK, pairs=2, rounds=4, rows=[], faults=[])
        for mode in bench.MODES:
            for layout in bench.LAYOUTS:
                data["faults"].append(bench.fault_probe(BINARY, mode, layout, callbacks))
        for cell in bench.schedule(2):
            data["rows"].append(bench.trial(BINARY, cell, 4, callbacks))
        with contextlib.redirect_stdout(io.StringIO()) as out:
            bench.report(data)
        self.assertIn("Validated 24 runs, 4 error probes", out.getvalue())

    def test_wal_damage_is_rejected(self):
        ids, base, operations, _ = bench.fixture(0, 4, "distinct", 4)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            bench.seed(root, base)
            with callbacks(BINARY, root, ids, "group", False) as (handles, api):
                bench.measure(handles, api, operations)
            wal = (root / "layer.wal").read_bytes()
        self.assertEqual(sum(bench.batches(wal, ids, operations)), 16)
        for bad in (wal[:40], wal[:-1], wal[:8] + bytes(32) + wal[40:], wal[:190] + b"bad" + wal[193:]):
            with self.assertRaises(ValueError):
                bench.batches(bad, ids, operations)


if __name__ == "__main__":
    unittest.main()
