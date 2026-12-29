"""Offline checks for comparator fairness, evidence integrity and guest cleanup."""

import contextlib
import copy
import io
import json
import os
import random
import sys
import tempfile
import unittest
import xml.etree.ElementTree as xml
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "lsvd_lab"))
import barriers
import boat
import guest
import plot
import report
import sync_report
import volume
import workload as trace

CHECKS = {
    "spread_4096": "dd9ddaaf7cd48bf29ed7e37d445f20859a09226c26d492ccdefea7dc31ca02bc",
    "spread_16384": "35c1dd6e8627b6b493c0e1e895c2fee6b0dfc209361740f2a61b01e3589b2630",
    "hot_4096": "8d317a9ef32427816227f7615cf2d2dbbf35b08acf7f32af60ca36bcf3b11c12",
}


class Trace(unittest.TestCase):
    def test_disjoint_first_touches_and_identical_replays(self):
        reads = list(trace.reads(trace.SEED))
        self.assertEqual(reads[0][1:], reads[1][1:])
        self.assertEqual(reads[2][1:], reads[3][1:])
        writes = list(trace.writes(trace.SEED))
        traces = [(block, offsets) for _, block, offsets in reads[::2]]
        traces.extend((block, [p for p, _ in pairs]) for _, block, pairs in writes[:2])
        pages = set()
        for block, points in traces:
            self.assertEqual(len(points), trace.COUNT)
            self.assertNotEqual(points, sorted(points))
            for offset in points:
                volume.Volume.aligned(offset, block)
                self.assertEqual(offset % block, 0)
                self.assertTrue(0 <= offset <= trace.SIZE - block)
                self.assertNotIn(offset // trace.PAGE, pages)
                pages.add(offset // trace.PAGE)
        hot = writes[2][2]
        self.assertEqual({p for p, _ in hot}, {0})
        self.assertEqual(len({b for _, b in hot}), trace.COUNT)
        self.assertEqual(trace.expected(trace.SEED), CHECKS)

    def test_all_permutations_and_counter_limits(self):
        labels = ["lsvd", "baseline", "candidate"]
        batches = trace.order(labels, 6)
        self.assertEqual(len(set(batches)), 6)
        for index in range(3):
            for label in labels:
                self.assertEqual(sum(b[index] == label for b in batches), 2)
        samples = list(range(1, 129))
        random.Random(0).shuffle(samples)
        row = trace.metrics(samples, sum(samples), 4096)
        self.assertEqual((row["p50_ns"], row["p95_ns"], row["p99_ns"]), (64, 122, 127))
        with self.assertRaises(ValueError):
            trace.metrics(samples, sum(samples) - 1, 4096)
        with self.assertRaises(ValueError):
            trace.metrics(samples[:-1], sum(samples), 4096)
        for pos, size in ((-1, 4096), (1, 4096), (0, 0), (512, 1)):
            with self.assertRaises(ValueError):
                volume.Volume.aligned(pos, size)

    def test_checkpoints_observe_flushed_bytes_before_close(self):
        block = 4096
        changes = [(i, bytes([i]) * block) for i in (1, 2, 3)]
        reads = [("check", block, [0] * trace.COUNT)]
        writes = [(str(i), block, [(0, body)] * trace.COUNT) for i, body in changes]
        calls = []
        with (
            tempfile.TemporaryDirectory() as tmp,
            tempfile.TemporaryFile(dir=tmp) as data,
            patch.object(guest, "SIZE", block),
            patch.object(guest, "initial", return_value=bytes(block)),
            patch.object(guest, "syncfs", side_effect=lambda path: calls.append("sync")),
            patch.object(guest, "reads", return_value=reads),
            patch.object(guest, "writes", return_value=writes),
        ):
            data.truncate(block)

            def snapshot(name, digest):
                self.assertEqual(calls[-1], "sync")
                data.seek(0)
                body = data.read()
                self.assertEqual(digest, trace.digest(body))
                self.assertEqual(body, changes[int(name) - 1][1])
                calls.append(name)
            guest.exercise(data.fileno(), Path(tmp), trace.SEED, snapshot)
        self.assertEqual(calls, ["sync", "sync", "1", "sync", "sync", "2", "sync", "sync", "3"])

    def test_reject_invalid_revisions_before_launch(self):
        for pin in ("HEAD", "a" * 39, "g" * 40, "a" * 40 + "\n"):
            with self.assertRaises(boat.argparse.ArgumentTypeError):
                boat.revision(pin)
        self.assertEqual(boat.revision(boat.LSVD), boat.LSVD)

    def test_one_barrier_per_write_and_snapshot_before_close(self):
        events = []
        fds = []
        ops = [("spread_4096", 0, b"x" * 4096), ("spread_16384", 16384, b"y" * 16384)]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "objects" / "image"
            path.parent.mkdir()
            path.write_bytes(bytes(32768))

            def observe_fsync(fd):
                fds.append(fd)
                events.append("fsync")

            def checkpoint(objects, dest):
                events.append("copy")
                self.assertEqual(objects, path.parent)
                self.assertEqual(dest, root / "v" / "objects")
                self.assertEqual(os.fstat(fds[-1]).st_ino, path.stat().st_ino)

            with (
                patch.object(barriers, "initial", return_value=path.read_bytes()),
                patch.object(barriers, "trace", return_value=ops),
                patch.object(barriers.guest, "syncfs", side_effect=lambda _: events.append("syncfs")),
                patch.object(barriers.os, "fsync", side_effect=observe_fsync),
                patch.object(barriers.shutil, "copytree", side_effect=checkpoint),
            ):
                rows, checksum = barriers.measure(path, root)
            self.assertEqual(events, ["syncfs", "fsync", "syncfs", "fsync", "syncfs", "copy"])
            self.assertEqual([r["bytes"] for r in rows], [4096, 16384])
            self.assertEqual(checksum, trace.digest(b"x" * 4096 + bytes(12288) + b"y" * 16384))

    def test_cleanup_on_failed_benchmark(self):
        lab = Mock()
        lab.launch.return_value = ["bx_lab"]
        lab.find_owned.return_value = []
        with (
            patch.object(sys, "argv", ["boat.py", "--new"]),
            patch.object(boat, "package", return_value={}),
            patch.object(boat, "LAB", return_value=lab),
            patch.object(boat, "execute", side_effect=RuntimeError("verification failed")),
            patch.object(boat.signal, "signal"),
            contextlib.redirect_stdout(io.StringIO()),
            self.assertRaisesRegex(RuntimeError, "verification failed"),
        ):
            boat.main()
        lab.launch.assert_called_once_with(1)
        lab.stop_owned.assert_called_once()
        lab.find_owned.assert_called_once()


class Evidence(unittest.TestCase):
    def setUp(self):
        trials = []
        revisions = {"lsvd": boat.LSVD, "baseline": boat.BASELINE}
        for label in revisions:
            rows = {}
            for key, size, _ in trace.reads(trace.SEED):
                rows[key] = trace.metrics([1] * trace.COUNT, 256, size)
            for key, size, _ in trace.writes(trace.SEED):
                rows[key] = dict(trace.metrics([1] * trace.COUNT, 128, size),
                                 flush_ns=8, syncfs_ns=4, published_ns=140, store_growth_bytes=888)
                if label == "baseline":
                    rows[key].update(local_fsync_ns=2, publisher_ns=4, write_received_bytes=1024,
                                     drain_received_bytes=0, publish_received_bytes=0)
            trials.append(dict(engine=label, seed=trace.SEED, sha256=CHECKS.copy(), workloads=rows))
        recovery = dict(sqlite_synchronous=2, survived_sigkill={
            "write": False, "sync": True, "dsync": True, "fsync": True, "fdatasync": True, "close": True
        })
        self.data = dict(
            trials=trials, rounds=1, revisions=revisions, image_bytes=trace.SIZE,
            recovery={"baseline": recovery},
            binary_sha256={k: "0" * 64 for k in revisions},
            archive_sha256={k: "0" * 64 for k in (*revisions, "harness")},
        )

    def test_missing_trial_or_wrong_order(self):
        with patch.object(report, "expected", return_value=CHECKS):
            report.validate(self.data)
            self.data["trials"].reverse()
            with self.assertRaisesRegex(ValueError, "test order"):
                report.validate(self.data)
            self.data["trials"].pop()
            with self.assertRaisesRegex(ValueError, "incomplete"):
                report.validate(self.data)

    def test_chart_requires_verified_three_way_results(self):
        with patch.object(report, "expected", return_value=CHECKS):
            with self.assertRaisesRegex(ValueError, "three-way"):
                plot.render(self.data)
            extra = copy.deepcopy(self.data["trials"][-1])
            extra["engine"] = "candidate"
            self.data["trials"].append(extra)
            for key in ("revisions", "binary_sha256", "archive_sha256", "recovery"):
                self.data[key]["candidate"] = self.data[key]["baseline"]
            self.data["started_utc"] = "2026-01-01T00:01:30Z"
            with self.assertRaisesRegex(ValueError, "distinct"):
                plot.render(self.data, self.data)
            other = copy.deepcopy(self.data)
            other["started_utc"] = "2026-01-01T01:01:30Z"
            other["trials"][-1]["workloads"]["repeat_4096"]["wall_ns"] = 255
            pooled = report.paired(self.data, other)
            self.assertEqual(report.wins(pooled, "repeat_4096", "wall_ns", "lsvd"), "1/2")
            self.assertIn("1/2", report.markdown(pooled))
            chart = xml.fromstring(plot.render(self.data, other))
            other["binary_sha256"]["lsvd"] = "f" * 64
            with self.assertRaisesRegex(ValueError, "replicate"):
                plot.render(self.data, other)
            self.assertEqual(chart.attrib["role"], "img")
            self.assertIn("Astra after", list(chart.itertext()))
            extra["sha256"]["hot_4096"] = "0" * 64
            with self.assertRaisesRegex(ValueError, "data mismatch"):
                plot.render(self.data)

    def test_no_credit_for_corrupt_or_unflushed_run(self):
        with patch.object(report, "expected", return_value=CHECKS):
            trial = self.data["trials"][0]
            trial["sha256"]["spread_4096"] = "0" * 64
            with self.assertRaisesRegex(ValueError, "data mismatch"):
                report.validate(self.data)
            trial["sha256"] = CHECKS.copy()
            trial["workloads"]["spread_4096"]["published_ns"] -= 1
            with self.assertRaisesRegex(ValueError, "publication cost"):
                report.validate(self.data)
            self.data["recovery"]["baseline"]["survived_sigkill"]["fsync"] = False
            with self.assertRaisesRegex(ValueError, "lost fsync"):
                report.validate(self.data)


class PerWriteEvidence(unittest.TestCase):
    def setUp(self):
        folder = Path(__file__).resolve().parents[1] / "docs" / "benchmarks"
        self.data = json.loads((folder / "lsvd-sync-dac16fa.json").read_bytes())

    def test_sync_plot_and_trace(self):
        chart = xml.fromstring(sync_report.render(self.data))
        labels = list(chart.itertext())
        self.assertIn("Astra after", labels)
        self.assertIn("LSVD", labels)
        self.assertIn("p95 total", sync_report.markdown(self.data))
        self.assertEqual(sync_report.p95([{"total_ns": n * 10**6} for n in range(1, 33)]), 31)

    def test_reverse_comparison_tracks_revisions(self):
        reverse = copy.deepcopy(self.data)
        reverse["started_utc"] = "2026-12-29T04:00:00+00:00"
        with self.assertRaisesRegex(ValueError, "revisions"):
            sync_report.order_check(self.data, reverse)
        for field in ("revisions", "archive_sha256", "binary_sha256", "engines", "diagnostics"):
            pair = reverse[field]
            pair["baseline"], pair["candidate"] = pair["candidate"], pair["baseline"]
        result = sync_report.order_check(self.data, reverse)
        self.assertIn("dac16fa | 4096 | 178.522 | 178.522", result)
        reverse["archive_sha256"]["harness"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "archive_sha256"):
            sync_report.order_check(self.data, reverse)

    def test_reverse_probe_uses_swapped_sources(self):
        guest_result = copy.deepcopy(self.data)
        for key in ("engines", "diagnostics", "binary_sha256"):
            pair = guest_result[key]
            pair["baseline"], pair["candidate"] = pair["candidate"], pair["baseline"]
        guest_result["started_utc"] = "2026-12-29T04:00:00+00:00"
        with tempfile.TemporaryDirectory() as tmp, patch.object(boat, "download", return_value=guest_result):
            lab = Mock(output=Path(tmp))
            data = self.data
            reverse = boat.sync_probe(lab, "bx_lab", data["revisions"], data["archive_sha256"],
                                      data["probe_sha256"], reverse=True)
            self.assertIn("--base candidate --candidate baseline", lab.shell.call_args.args[1])
            self.assertEqual(json.loads((lab.output / "barriers-reverse.json").read_bytes()), reverse)
            sync_report.order_check(self.data, reverse)

    def test_incomplete_or_inconsistent_data_fails_validation(self):
        for field, value, message in (
            ("offset", -1, "operation order"),
            ("total_ns", 1, "completion time"),
            ("publisher_ns", 0, "inconsistent fsync"),
            ("write_received_bytes", -1, "traffic counter"),
        ):
            with self.subTest(field=field):
                evidence = copy.deepcopy(self.data)
                evidence["engines"]["candidate"]["writes"][0][field] = value
                with self.assertRaisesRegex(ValueError, message):
                    sync_report.validate(evidence)
        self.data["diagnostics"]["baseline"].pop()
        with self.assertRaisesRegex(ValueError, "incomplete diagnostic"):
            sync_report.validate(self.data)
        self.data["engines"]["lsvd"]["sha256"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "checksum"):
            sync_report.validate(self.data)


if __name__ == "__main__":
    unittest.main(verbosity=2)
