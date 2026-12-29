"""DRIFT_BIN=/path/to/drift python3 -IB tests/test_boat_sparse_handoff.py

Run the live lab's Linux tail edit and cold Mac journal recovery without a
kernel mount. The independent reader checks the published asset in the store.
"""

import contextlib
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
from drive_contention import astra, astra_auth, service
import astra_mount
import boat_drives
import drive_peer
from reference.driftfs.repo import Repo

BINARY = os.environ.get("DRIFT_BIN")
SCENE = "Shared/scene.bin"


class SparseHandoff(unittest.TestCase):
    def test_linux_edit_survives_cold_mac_publication(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            with service(home, [], BINARY) as url:
                keys = home / "keys"
                for actor in ("agent-a", "worker", "desktop"):
                    with contextlib.redirect_stdout(io.StringIO()):
                        self.assertEqual(astra_auth.main([
                            "add", "--name", actor, "--branch", "main", "--subtree", "Shared",
                            "--auth-file", str(home / "users.json"), "--output-dir", str(keys),
                        ]), 0)
                seed = home / "seed"
                seed.write_bytes(b"B" * drive_peer.SIZE)
                subprocess.run(
                    [sys.executable, "-IB", ROOT / "scripts/astra.py", "push", seed, SCENE],
                    env=dict(os.environ, ASTRA_URL=url, ASTRA_BRANCH="main",
                             ASTRA_TOKEN_FILE=str(keys / "agent-a.token")),
                    stdout=subprocess.DEVNULL, timeout=60, check=True,
                )
                with (
                    contextlib.closing(astra.Gateway(url, keys / "worker.token")) as api,
                    contextlib.closing(astra_mount.FileSystem(api, "main", home / "worker")) as fs,
                    contextlib.closing(astra_mount.Operations(fs)) as ops,
                ):
                    handle = ops.open("/" + SCENE, os.O_RDWR)
                    offset, marker = drive_peer.OFFSET, drive_peer.MARKER
                    self.assertEqual(ops.read(None, len(marker), offset, handle), b"B" * len(marker))
                    self.assertEqual(ops.write(None, marker, offset, handle), len(marker))
                    ops.fsync(None, 0, handle)
                    ops.release(None, handle)
                    self.assertTrue(fs.synchronize(force=True))
                    meter = api.json("meter")
                    self.assertEqual((meter["patches"], meter["patch_bytes"]), (1, len(marker)))
                    self.assertEqual(meter["whole_files"], 0)
                    self.assertTrue(0 < meter["file_bytes"] < 4 << 20)
                    base = fs.pin
                token = (keys / "desktop.token").read_text().strip()
                result = boat_drives.recover_sparse(url, token, base)

            self.assertEqual(result["dirty_pages"], 40)
            self.assertEqual(result["after_restart"]["patch_bytes"], 40)
            final = Repo(home / "objects").snapshot()
            self.assertEqual(final.id, result["commit"])
            self.assertEqual(final.commit["parents"], [base])
            self.assertEqual(hashlib.sha256(final.read(SCENE)).hexdigest(), result["expected_sha256"])
            if BINARY:
                report = subprocess.check_output(
                    [BINARY, "--store", home / "objects", "verify", final.id, "--history"],
                    env={}, timeout=60,
                )
                self.assertEqual(json.loads(report)["verified"], final.id)


if __name__ == "__main__":
    unittest.main(verbosity=2)
