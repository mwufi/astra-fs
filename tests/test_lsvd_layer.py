"""Offline checks for the four-way local durability lab. No VM or mount required."""

import contextlib
import io
import itertools
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as xml
from collections import Counter
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "lsvd_lab"))
import boat
import guest
import layer_boat
import layer_driver
import layer_guest
import layer_plot
import layer_report
import layer_veto
import layer_workload as plan
from workload import COUNT, SEED, SIZE, digest

DATA = Path(__file__).resolve().parents[1] / "docs/benchmarks"
TRACES = ("26d60c3", "cd561f3")


def evidence(pin):
    return json.loads((DATA / f"lsvd-layer-{pin}.json").read_bytes())


class LayerHarness(unittest.TestCase):
    def test_guest_entrypoints_only_import_uploaded_modules(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            for name in (*boat.HARNESS, *layer_boat.PROGRAMS, "layer_veto.py"):
                shutil.copyfile(boat.HERE / name, folder / name)
            for name in ("layer_veto.py", "layer_guest.py", "layer_driver.py"):
                with self.subTest(name=name):
                    subprocess.run(
                        [sys.executable, "-BES", name, "--help"],
                        cwd=folder,
                        env={"PATH": os.defpath},
                        stdout=subprocess.DEVNULL,
                        timeout=15,
                        check=True,
                    )

    def test_missing_control_archive_never_starts_a_guest(self):
        with (
            patch.object(boat, "LAB") as lab,
            patch.object(boat, "package", return_value={}),
            patch.object(layer_boat.subprocess, "run", side_effect=RuntimeError("archive missing")),
            patch.object(sys, "argv", ["layer_boat.py", "--new", "--revision", "a" * 40]),
            patch.object(layer_boat.signal, "signal"),
            self.assertRaisesRegex(RuntimeError, "archive missing"),
        ):
            layer_boat.main()
        lab.assert_not_called()

    def test_balanced_positions_and_neighbors(self):
        for n in (plan.ROUNDS, 2 * plan.SINGLES):
            orders = list(plan.orders(n))
            self.assertEqual(orders, list(plan.orders(n)))
            for i in range(0, n, 4):
                rows = orders[i : i + 4]
                for order in rows:
                    self.assertCountEqual(order, plan.ENGINES)
                for position in zip(*rows, strict=True):
                    self.assertCountEqual(position, plan.ENGINES)
                neighbors = Counter(pair for row in rows for pair in itertools.pairwise(row))
                self.assertEqual(neighbors, Counter(itertools.permutations(plan.ENGINES, 2)))
        with self.assertRaises(ValueError):
            list(plan.orders(5))

    def test_random_repeated_addresses_and_content(self):
        earlier = {}
        for name, width, edits in plan.batches(SEED):
            addresses = [offset for offset, _ in edits]
            self.assertEqual(len(edits), COUNT)
            self.assertNotEqual(addresses, sorted(addresses))
            self.assertEqual(len({body for _, body in edits}), COUNT)
            for offset, body in edits:
                self.assertEqual(offset % width, 0)
                self.assertEqual(len(body), width)
                self.assertTrue(0 <= offset <= SIZE - width)
            if name.startswith("spread_"):
                earlier[width] = set(addresses)
                self.assertEqual(len(earlier[width]), COUNT)
            else:
                self.assertEqual(len(set(addresses)), 16)
                self.assertTrue(set(addresses) < earlier[width])
                self.assertEqual(set(Counter(addresses).values()), {8})
        self.assertEqual(len(list(plan.singles())), 2 * plan.SINGLES)

    def test_lsvd_sync_flags_and_dirty_close_call_real_flush(self):
        volume = Mock()
        volume.write.return_value = 4096
        disk = layer_driver.SyncDisk(volume)
        for flags in (0, os.O_SYNC, os.O_DSYNC):
            volume.reset_mock()
            fh = disk.open("/volume", os.O_RDWR | flags)
            disk.write(None, b"z" * 4096, 0, fh)
            self.assertEqual(volume.flush.call_count, int(bool(flags)))
            disk.flush(None, fh)
            disk.flush(None, fh)
            volume.flush.assert_called_once_with()
        disk.fsync(None, 1, fh)
        self.assertEqual(volume.flush.call_count, 2)

    def test_complete_barrier_and_guest_sync_are_inside_the_same_timer(self):
        with tempfile.TemporaryDirectory() as temp, tempfile.TemporaryFile() as stream:
            home = Path(temp)
            events = []
            with (
                patch.object(layer_guest, "clock", side_effect=[1, 2, 4, 6, 10, 15]),
                patch.object(os, "fsync", side_effect=lambda fd: events.append(("fsync", fd))),
                patch.object(guest, "syncfs", side_effect=lambda path: events.append(("syncfs", path))),
            ):
                row = layer_guest.timed_write(stream.fileno(), home, [(0, b"z" * 4096)], 0)
            self.assertEqual(events, [("fsync", stream.fileno()), ("syncfs", home)])
            self.assertEqual(row["ack_ns"], 5)
            self.assertEqual(row["flush_ns"], 4)
            self.assertEqual(row["syncfs_ns"], 5)
            self.assertEqual(row["total_ns"], 14)
            self.assertEqual(layer_report.validate_row("lsvd", row, 0, 4096), 15)
            with self.assertRaisesRegex(ValueError, "overlapping"):
                layer_report.validate_row("lsvd", row, 2, 4096)
            row["total_ns"] -= 1
            with self.assertRaisesRegex(ValueError, "boundary"):
                layer_report.validate_row("lsvd", row, 0, 4096)

    def test_v1_local_needs_only_the_database_and_wal_beside_the_objects(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "objects").mkdir()
            (root / "cache").mkdir()
            (root / "objects/blob").write_bytes(b"base")
            for ext in ("", "-wal", "-shm"):
                (root / "cache" / ("writes.sqlite" + ext)).write_bytes(b"journal")

            def verify(command, **kwargs):
                reader = Path(command[5])
                self.assertNotEqual(root, reader)
                self.assertEqual((reader / "objects/blob").read_bytes(), b"base")
                if command[4] == "v1_local":
                    self.assertEqual(
                        {p.name for p in (reader / "cache").iterdir()},
                        {"writes.sqlite", "writes.sqlite-wal"},
                    )
                else:
                    self.assertFalse((reader / "cache").exists())
                (reader / "sha256").write_text(digest(b"image"))

            with patch.object(layer_guest.subprocess, "run", side_effect=verify):
                for engine in ("v1_local", "v1_publish", "lsvd"):
                    self.assertEqual(layer_guest.new_reader(engine, root), digest(b"image"))

    def test_crash_contract_accepts_unsynced_loss_only(self):
        old, new = "old", "complete"
        with patch.object(plan, "crash_checks", return_value={"old": old, "new": new}):
            rows = []
            for engine, mode in plan.cases():
                row = {"engine": engine, "mode": mode, "sha256": new if mode in plan.BARRIERS else old}
                if engine == "lsvd":
                    row["original_cache_sha256"] = row["sha256"]
                rows.append(row)
            layer_report.validate_crashes(rows)
            victim = next(r for r in rows if r["engine"] == "lsvd" and r["mode"] == "fsync")
            victim["original_cache_sha256"] = old
            with self.assertRaisesRegex(ValueError, "SIGKILL"):
                layer_report.validate_crashes(rows)
            victim["original_cache_sha256"] = new
            rows[0]["sha256"] = "partial"
            with self.assertRaisesRegex(ValueError, "torn"):
                layer_report.validate_crashes(rows)

    def test_cleanup_if_setup_fails(self):
        lab = Mock()
        lab.launch.return_value = ["one"]
        lab.find_owned.return_value = []
        with (
            patch.object(boat, "LAB", return_value=lab),
            patch.object(boat, "package", return_value={}),
            patch.object(layer_boat, "setup", side_effect=RuntimeError("bad archive")),
            patch.object(sys, "argv", ["layer_boat.py", "--new", "--revision", layer_veto.OLD]),
            patch.object(layer_boat.signal, "signal"),
            contextlib.redirect_stdout(io.StringIO()),
            self.assertRaisesRegex(RuntimeError, "bad archive"),
        ):
            layer_boat.main()
        lab.launch.assert_called_once_with(1)
        lab.stop_owned.assert_called_once_with()
        lab.find_owned.assert_called_once_with()


class Evidence(unittest.TestCase):
    def test_same_driver_and_comparator_and_matching_fault_binaries(self):
        initial, revised = map(evidence, TRACES)
        self.assertEqual(initial["revisions"]["baseline"], layer_veto.OLD)
        self.assertEqual(revised["revisions"]["baseline"], layer_boat.DEFAULT)
        self.assertEqual(initial["program_sha256"], revised["program_sha256"])
        for key in ("harness", "lsvd"):
            self.assertEqual(initial["archive_sha256"][key], revised["archive_sha256"][key])
        self.assertEqual(initial["binaries"]["lsvd"], revised["binaries"]["lsvd"])
        controls = revised["gates"]["results"]
        self.assertEqual(controls["control"]["sha256"], initial["binaries"]["layer"])
        self.assertEqual(controls["current"]["sha256"], revised["binaries"]["layer"])
        with (
            patch.dict(controls["current"], sha256="a" * 64),
            self.assertRaisesRegex(ValueError, "different tested"),
        ):
            layer_report.provenance(revised)
        for key in ("strict", "native-unit", "native-eio"):
            with (
                self.subTest(key=key),
                patch.dict(revised["preflight"], {key: 0}),
                self.assertRaises(ValueError),
            ):
                layer_report.provenance(revised)

    def test_file_barrier_times_pair_the_actual_calls(self):
        revised = evidence("cd561f3")
        for engine in plan.ENGINES:
            for size in layer_report.WIDTHS:
                expected = [
                    r["total_ns"] - r["syncfs_ns"]
                    for r in revised["single"][engine]["writes"]
                    if r["block_bytes"] == size
                ]
                self.assertEqual(layer_report.single(revised, engine, size, "through_fsync_ns"), expected)

    def test_fail_if_preflight_missing_or_skipped(self):
        data = evidence(TRACES[0])
        old = layer_veto.OLD
        with self.assertRaisesRegex(ValueError, "missing native checks"):
            layer_report.provenance({**data, "preflight": {}})
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "native.log").write_text(
                "Layer protocol, readback, SYNC, SIGKILL, STOP and corruption checks passed\n"
            )
            for name in layer_boat.SUITES:
                (folder / (name + ".log")).write_text("Ran 13 tests in 3.42s\n\nOK\n")
            self.assertEqual(layer_boat.checked(folder, old)["test_astra_mount"], 13)
            (folder / "test_astra_mount.log").write_text("Ran 13 tests in 3.42s\n\nOK (skipped=1)\n")
            with self.assertRaisesRegex(ValueError, "incomplete checks for test_astra_mount"):
                layer_boat.checked(folder, old)

    def test_source_images_and_plots(self):
        for pin in TRACES:
            with self.subTest(revision=pin):
                result = evidence(pin)
                self.assertEqual(result["revisions"]["baseline"][:7], pin)
                layer_report.validate(result)
                for chart in layer_plot.charts(result):
                    svg = chart(result)
                    xml.fromstring(svg)
                    recorded = DATA / f"lsvd-layer-{pin}-{chart.__name__}.svg"
                    self.assertEqual(recorded.read_bytes(), svg.encode())

    def test_omitted_barrier_overlap_and_short_record_are_invalid(self):
        row = evidence(TRACES[0])["single"]["layer"]["writes"][0]
        for changes, error in (
            ({"flush_ns": 0}, "boundary"),
            ({"syncfs_ns": 0}, "boundary"),
            ({"object_growth": row["object_growth"] - 1}, "byte count"),
            ({"start_ns": -1}, "overlapping"),
            ({"block_bytes": 0}, "block size"),
        ):
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, error):
                layer_report.validate_row("layer", {**row, **changes}, 0, 4096)

    def test_wrong_image_or_order_is_invalid(self):
        data = evidence(TRACES[0])
        trials = data["batch"]
        for changes, error in (
            ({"checks": {}}, "independent batch image"),
            ({"seed": SEED + 1}, "order or seed"),
            ({"engine": trials[1]["engine"]}, "order or seed"),
        ):
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, error):
                layer_report.validate_batches([{**trials[0], **changes}, *trials[1:]])
        singles = data["single"]
        singles["layer"]["writes"][0]["offset"] += 1
        with self.assertRaisesRegex(ValueError, "order or address"):
            layer_report.validate_singles(singles)

    def test_replay_veto_needs_both_modes_and_the_known_failing_control(self):
        results = {}
        for label, version in (("control", "01"), ("current", "02")):
            cases = {
                case: dict.fromkeys(layer_veto.MODES, "complete" if case == "clean" else "rejected")
                for case in layer_veto.CASES
            }
            results[label] = {"cases": cases, "format": f"ALOG/{version}"}
        control = results["control"]["cases"]
        with self.assertRaisesRegex(ValueError, "control failed missing_batch"):
            layer_veto.validate(results)
        control["missing_batch"] = dict.fromkeys(layer_veto.MODES, "prior")
        layer_veto.validate(results)
        for case in ("missing_batch", "changed_base", "torn_tail"):
            for mode in layer_veto.MODES:
                observed = results["current"]["cases"][case]
                with (
                    patch.dict(observed, {mode: "prior"}),
                    self.assertRaisesRegex(ValueError, f"current failed {case}"),
                ):
                    layer_veto.validate(results)


if __name__ == "__main__":
    unittest.main()
