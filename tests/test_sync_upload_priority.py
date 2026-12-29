"""An unrelated small project save reaches peers ahead of a large render."""

import os
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from bench_sync_upload_order import BLOCK, EDIT, SIZE, trial


class UploadPriority(unittest.TestCase):
    @unittest.skipUnless(os.getenv("DRIFT_BIN"), "set DRIFT_BIN to a native build")
    def test_project_edit_publishes_before_render(self):
        result = trial("render", "closed", 0)
        self.assertEqual(result["commits"], ["project", "render"])
        self.assertEqual(result["upload_bytes"], SIZE + len(EDIT))
        self.assertGreater(result["render_ack_ms"], result["peer_ms"])
        self.assertEqual(result["render_puts"], (SIZE + BLOCK - 1) // BLOCK)


if __name__ == "__main__":
    unittest.main()
