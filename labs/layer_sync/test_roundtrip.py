"""Run with ASTRA_LAYER_BIN, ASTRA_PACK_BIN and optionally ASTRA_PEER_LAYER_BIN."""

import hashlib
import json
import os
from pathlib import Path
import random
import struct
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
LAYER = os.environ.get("ASTRA_LAYER_BIN")
PACK = os.environ.get("ASTRA_PACK_BIN")
PEER = os.environ.get("ASTRA_PEER_LAYER_BIN")


@unittest.skipUnless(LAYER and PACK, "set ASTRA_LAYER_BIN and ASTRA_PACK_BIN")
class RoundTrip(unittest.TestCase):
    def test_two_native_layers_via_conditional_object_storage(self):
        command = [
            sys.executable, "-IB", ROOT / "scripts/layer_roundtrip.py",
            LAYER, PACK, "--mib", "1",
        ]
        if PEER:
            command.extend(["--peer-layer", PEER])
        result = subprocess.run(command, capture_output=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["store"], "memory")
        self.assertEqual(report["protocol"], "APACK01")
        self.assertIn(report["initial_wal_bytes"], (8, 40))
        self.assertEqual(report["base_bytes"], 1 << 20)
        expected = hashlib.sha256(b"ABASE01\n")
        rng = random.Random(712)
        for fid in (2, 10):
            expected.update(struct.pack("<IQ", fid, 1 << 19))
            expected.update(hashlib.sha256(rng.randbytes(1 << 19)).digest())
        self.assertEqual(report["base_fingerprint"], expected.hexdigest())
        self.assertEqual([r["case"] for r in report["rounds"]],
                         ["single", "rewrite_1", "rewrite_2", "batch"])
        self.assertEqual([r["verified_sequence"] for r in report["rounds"]], [1, 2, 3, 4])
        calls = report["initial_requests"] + report["rival_requests"]
        for row, count in zip(report["rounds"], [1, 1, 1, 128]):
            self.assertEqual(row["edits"], count)
            self.assertEqual(row["edit_bytes"], 4096 * count)
            length = 88 + (16 + 4096) * count
            self.assertEqual(row["pack_bytes"], length)
            for stage in ("driver_sync", "export", "validate", "publish", "fetch_verify",
                          "apply_sync", "through_peer_sync", "readback"):
                self.assertGreaterEqual(row[stage + "_ms"], 0)
            self.assertGreaterEqual(row["through_peer_sync_ms"], row["driver_sync_ms"])
            requests = row["publish_requests"] + row["peer_requests"]
            self.assertEqual(
                [(r["method"], r["object"], r["bytes"], r["status"]) for r in requests],
                [
                    ("PUT", "pack", length, 200), ("GET", "pack", length, 200),
                    ("PUT", "head", 32, 200), ("GET", "head", 32, 200),
                    ("GET", "pack", length, 200),
                ],
            )
            calls.extend(requests)

        self.assertEqual(report["checks"], {
            "exact_retry": True, "rejected_conflict": True,
            "rejected_rollback": True, "rejected_fork": True,
        })
        self.assertTrue(all(r["method"] == "GET" for r in report["retry_requests"]))
        failed = [r for r in report["conflict_requests"] if r["status"] != 200]
        self.assertEqual(failed, [dict(method="PUT", object="head", status=412, bytes=32)])
        calls.extend(report["retry_requests"] + report["conflict_requests"])
        self.assertEqual(report["requests"], len(calls))
        self.assertEqual(report["body_bytes"], sum(r["bytes"] for r in calls))
        self.assertEqual(sum(r["method"] == "PUT" and r["object"] == "head"
                             and r["status"] == 200 for r in calls), 4)


if __name__ == "__main__":
    unittest.main()
