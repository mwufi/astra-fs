"""Check the SDK worker's binary boundary without credentials or a network."""

import io
import os
import struct
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import s3_bridge as bridge

BASE = "1" * 64
NEXT = "2" * 64


class Worker(unittest.TestCase):
    def setUp(self):
        self.store = Mock()
        self.output = io.BytesIO()

    def request(self, *frames):
        stream = io.BytesIO("".join(frames).encode("ascii"))
        with patch.object(bridge, "open_store", return_value=self.store):
            bridge.serve("s3://example/fixture", stream, self.output)
        return self.output.getvalue()

    def test_create_and_update_use_separate_preconditions(self):
        self.store.read_ref.return_value = (BASE.encode(), '"opaque"')
        frames = self.request(
            f"cas\trefs/main\t\t{BASE}\t0\n",
            f"cas\trefs/main\t{BASE}\t{NEXT}\t0\n",
        )
        self.assertEqual(frames, bytes(10))
        self.store.read_ref.assert_called_once_with("refs/main")
        self.assertEqual(
            [c.args for c in self.store.cas.call_args_list],
            [("refs/main", None, BASE.encode()), ("refs/main", '"opaque"', NEXT.encode())],
        )

    def test_missing_stale_and_malformed_refs_do_not_publish(self):
        self.store.read_ref.side_effect = [
            bridge.Missing("private"),
            (NEXT.encode(), '"other"'),
            (b"private", '"bad"'),
            (BASE.encode(), None),
        ]
        frame = f"cas\trefs/main\t{BASE}\t{NEXT}\t0\n"
        self.assertEqual(
            self.request(frame * 4), b"".join(struct.pack("<BI", s, 0) for s in (3, 3, 1, 1))
        )
        self.store.cas.assert_not_called()

    def test_invalid_write_requests_cannot_bypass_cas(self):
        frames = self.request(
            "put\trefs/main\t\t\t3\nbad",
            f"cas\tpacks/x\t\t{NEXT}\t0\n",
            f"cas\trefs/main\t*\t{NEXT}\t0\n",
            "cas\trefs/main\t\tbad\t0\n",
            f"cas\trefs/{BASE}\t\t{NEXT}\t0\n",
            "range\tpacks/x\t0\t134217729\t0\n",
        )
        self.assertEqual(frames, struct.pack("<BI", 1, 0) * 6)
        self.assertFalse(self.store.mock_calls)

    def test_unsafe_endpoint_rejected_before_storage_io(self):
        client = Mock()
        self.store = bridge.S3Store("example", client=client)
        for url in ("http://example.invalid", "https://private@host", "https://host/?private"):
            with self.subTest(url=url):
                client.meta.endpoint_url = url
                self.output = io.BytesIO()
                self.assertEqual(self.request("get\trefs/main\t\t\t0\n"), struct.pack("<BI", 10, 0))
                client.get_object.assert_not_called()

    def test_standalone_setup_failure_emits_only_a_status(self):
        result = subprocess.run(
            [sys.executable, "-I", "-B", bridge.__file__, "s3://private@example/test"],
            env={"PATH": os.defpath, "AWS_EC2_METADATA_DISABLED": "true"},
            input=b"get\trefs/main\t\t\t0\n",
            capture_output=True,
            timeout=10,
            check=False,
        )
        self.assertEqual(result.stderr, b"")
        self.assertEqual(result.stdout, struct.pack("<BI", 10, 0))


if __name__ == "__main__":
    unittest.main()
