"""Replay the LSVD read fixture through two packaged R2 readers on loopback Moto."""

import contextlib
import json
import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / name) for name in ("scripts", "mac/Local", "mac/Drive", "")]

import astra
import test_r2
from filesystem import FileSystem

from scripts.lsvd_lab.workload import COUNT, PAGE, SEED, initial, offsets

BLOCK = 4096


class PackagedRanges(test_r2.Packaged):
    def test_wire(self):
        self.assertEqual(self.engine, "blood")
        data = initial()
        points = offsets(SEED, 0, BLOCK)
        source = self.root / "asset"
        source.write_bytes(data)
        with self.gateway(initialize=True) as (_, publish):
            publish("push", source, "clip")
        source.unlink()

        report = {}
        for policy in ("page", "adaptive"):
            home = self.root / policy
            with (
                self.gateway(home) as (port, _),
                contextlib.closing(
                    astra.Gateway(f"http://127.0.0.1:{port}", home / "access/viewer.token")
                ) as api,
                contextlib.closing(
                    FileSystem(api, api.head("main"), home / "drive", writable=False)
                ) as fs,
            ):
                self.assertTrue(fs.pages.small_ranges)
                fs.pages.small_ranges = policy == "adaptive"
                ino = fs.lookup(1, "clip")
                before = api.json("meter")
                self.assertEqual(before["engine"], "blood")
                self.meter.take()
                report[policy] = {}
                for phase in ("cold", "repeat"):
                    for offset in points:
                        self.assertEqual(fs.read(ino, offset, BLOCK), data[offset : offset + BLOCK])
                    after = api.json("meter")
                    wire = self.meter.take()
                    packs = [r for r in wire if "/packs/" in r.key]
                    self.assertTrue(all(r.status == 206 and r.span for r in packs))
                    size = sum(r.size for r in packs)
                    self.assertEqual(after["r2"]["pack_bytes"] - before["r2"]["pack_bytes"], size)
                    self.assertEqual(
                        after["r2"]["pack_requests"] - before["r2"]["pack_requests"], len(packs)
                    )
                    count = COUNT if phase == "cold" else 0
                    body = after["file_bytes"] - before["file_bytes"]
                    self.assertEqual(after["ranges"] - before["ranges"], count)
                    self.assertEqual(body, count * (BLOCK if fs.pages.small_ranges else PAGE))
                    if phase == "cold":
                        self.assertGreater(size, 0)
                    else:
                        self.assertFalse(wire)
                    report[policy][phase] = {
                        "http_bytes": body,
                        "pack_requests": len(packs),
                        "pack_bytes": size,
                    }
                    before = after
        self.assertLessEqual(
            report["adaptive"]["cold"]["pack_bytes"], report["page"]["cold"]["pack_bytes"]
        )
        print(json.dumps(report))


if __name__ == "__main__":
    if os.getenv("DRIFT_TEST_MOTO") != "1" or not os.getenv("ASTRA_TEST_BLOOD"):
        raise SystemExit(
            "Set DRIFT_TEST_MOTO=1 and ASTRA_TEST_BLOOD to a trusted native drift binary."
        )
    unittest.main(defaultTest="PackagedRanges.test_wire", verbosity=2)
