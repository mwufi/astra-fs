"""Exercise the standalone Git LFS protocol with a bounded, synthetic Blood child."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ADAPTER = Path(__file__).resolve().parents[1] / "scripts/astra-lfs"
BLOCK = 1 << 20
DATA = b"x" * BLOCK + b"finished"
OID = hashlib.sha256(DATA).hexdigest()
# Shorten only this test process's deadlines. No production environment overrides.
DRIVER = """
import runpy, sys
main = runpy.run_path(sys.argv[1])["main"]
main.__globals__.update(CAT_IDLE_MS=500, CAT_EXIT_SECONDS=0.5)
sys.exit(main())
"""
CHILD = """
import os, sys, time
from pathlib import Path
root = Path(sys.argv[2])
if sys.argv[3] == "head":
    print("a" * 64)
elif sys.argv[3] == "lfs-put":
    sys.exit(1)
elif sys.argv[3] == "cat":
    mode = (root / "mode").read_text()
    (root / "mode").write_text("ok")
    if mode != "silent":
        sys.stdout.buffer.write(b"x" * (1 << 20))
        sys.stdout.buffer.flush()
    if mode == "short":
        sys.exit(0)
    if mode == "slow":
        for byte in b"finished":
            time.sleep(0.12)
            os.write(1, bytes([byte]))
    elif mode == "partial":
        os.write(1, b"f")
    elif mode != "silent":
        os.write(1, b"finished")
    if mode not in ("ok", "slow"):
        if mode == "closed":
            os.close(1)
        (root / "pid").write_text(str(os.getpid()))
        time.sleep(2)
        (root / "escaped").touch()
"""


class LFSTimeout(unittest.TestCase):
    def exercise(self, mode, operation="download"):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        stage = root / "stage"
        stage.mkdir()
        binary = root / "drift"
        binary.write_text(f"#!{sys.executable} -IB\n" + CHILD)
        binary.chmod(0o700)
        (root / "mode").write_text(mode)
        request = dict(event=operation, oid=OID, size=len(DATA))
        if operation == "upload":
            source = root / "source"
            source.write_bytes(DATA)
            request["path"] = str(source)
        requests = [dict(event="init", operation=operation), request]
        if mode != "slow":
            requests.append(request)  # The same adapter must recover on the next object.
        requests.append(dict(event="terminate"))
        reply = subprocess.run(
            [sys.executable, "-IB", "-c", DRIVER, ADAPTER],
            input="".join(json.dumps(item) + "\n" for item in requests),
            env=dict(PATH=os.defpath, HOME=str(root), TMPDIR=str(stage),
                     DRIFT_BIN=str(binary), ASTRA_LFS_STORE=str(root)),
            text=True, capture_output=True, timeout=8, check=True,
        )
        events = [json.loads(line) for line in reply.stdout.splitlines()]
        self.assertEqual(events.pop(0), {})
        if mode != "slow":
            self.assertFalse((root / "escaped").exists(), "cat outlived its deadline")
            if mode != "short":
                with self.assertRaises(ProcessLookupError):
                    os.kill(int((root / "pid").read_text()), 0)
            first = next(i for i, event in enumerate(events) if event["event"] == "complete")
            error = events[first]
            self.assertEqual(set(error), {"event", "oid", "error"})
            self.assertEqual(error["oid"], OID)
            self.assertEqual(error["error"]["code"], 1)
            events = events[first + 1:]
        final = events.pop()
        self.assertEqual((final["event"], final["oid"]), ("complete", OID))
        self.assertNotIn("error", final)
        if operation == "download":
            delivered = Path(final["path"])
            self.assertEqual(list(stage.iterdir()), [delivered])
            self.assertEqual(delivered.read_bytes(), DATA)
            self.assertEqual([e["bytesSinceLast"] for e in events], [BLOCK, 8])
        else:
            self.assertEqual(list(stage.iterdir()), [])
            self.assertEqual(source.read_bytes(), DATA)

    def test_incomplete_or_stalled_download_is_discarded(self):
        for mode in ("silent", "partial", "short", "full", "closed"):
            with self.subTest(mode=mode):
                self.exercise(mode)

    def test_partial_read_during_uncertain_upload_recovery(self):
        self.exercise("partial", "upload")

    def test_continuous_sub_block_progress_can_outlast_the_idle_limit(self):
        self.exercise("slow")


if __name__ == "__main__":
    unittest.main()
