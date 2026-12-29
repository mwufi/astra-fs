"""Exercise Boat's peer result channel and gateway bounds with no hosts or mounts."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import boat_drives as drives


class Diagnostics(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.lab = Mock(output=Path(root.name), envfile="/lab/env", work="/lab")
        self.log = self.lab.output / "drive-peer-b.log"

    def peer(self, data, code):
        def shell(vm, command, *, timeout):
            self.assertEqual((vm, timeout), ("guest", 460))
            # Run the actual pipe and exit-status handling under the guest shell options.
            stub = """set -euo pipefail
            timeout() {
                echo "$PRIVATE" >&2
                printf '%s\\n' "$REPORT"
                return "$STATUS"
            }
            """
            result = subprocess.run(
                ["/bin/bash", "-c", stub + command], check=True, capture_output=True, timeout=5,
                env={"PATH": "/usr/bin:/bin", "PRIVATE": "stderr-marker",
                     "REPORT": data, "STATUS": str(code)},
            )
            self.assertFalse(result.stderr)
            return result.stdout

        self.lab.shell.side_effect = shell
        return drives.run_peer(self.lab, "guest", "b", "/lab/keys", "http://127.0.0.1:1")

    def test_nonzero_exit_preserves_only_safe_evidence(self):
        data = dict(role="b", success=False, failed_step="edit_scene", retries=3,
                    steps={"linux_request": 1.25, "/private/path": 4, "edit_scene": "private"},
                    elapsed_s=2, error="private", opened_commit="private", offset="private")
        with self.assertRaisesRegex(RuntimeError, "edit_scene .*exit 1, retries 3"):
            self.peer(json.dumps(data), 1)
        self.assertEqual(json.loads(self.log.read_bytes()), {
            "role": "b", "success": False, "failed_step": "edit_scene", "retries": 3,
            "steps": {"linux_request": 1.25}, "elapsed_s": 2, "exit_code": 1,
        })

    def test_reject_false_success_malformed_or_oversized_reports(self):
        ok = dict(role="b", success=True, mount_exit=0, opened_commit="a" * 64, private="private")
        self.assertTrue(self.peer(json.dumps(ok), 0)["success"])
        self.assertNotIn("private", self.log.read_text())
        for data, code in [(json.dumps(ok), 124), (json.dumps(dict(ok, role="a")), 0),
                           (json.dumps(dict(ok, mount_exit=1)), 0), ("private", 1),
                           (json.dumps(dict(ok, failed_step="private/path", retries=-1)), 0),
                           (json.dumps(ok) + " " * 4096, 0), ("", 137)]:
            with self.assertRaises(RuntimeError) as failure:
                self.peer(data, code)
            self.assertNotIn("private", str(failure.exception) + self.log.read_text())
            report = json.loads(self.log.read_bytes())
            self.assertIs(report["success"], False)
            self.assertEqual(report["role"], "b")
            self.assertEqual(report["exit_code"], code)

    def test_transport_error_never_replays_or_prints_the_command(self):
        self.lab.shell.side_effect = subprocess.TimeoutExpired("private command", 460)
        with self.assertRaisesRegex(RuntimeError, "peer b failed at transport") as failure:
            drives.run_peer(self.lab, "guest", "b", "/lab/keys", "http://127.0.0.1:1")
        self.lab.shell.assert_called_once()
        self.assertNotIn("private", str(failure.exception) + self.log.read_text())

    def launch(self, seconds, pid=123):
        self.lab.deadline = seconds
        self.lab.shell.return_value = b"astra_v1_" + b"0" * 64
        self.lab.call.return_value = json.dumps({"pid": pid})
        with (patch.object(drives.socket, "socket") as sock,
              patch.object(drives.time, "monotonic", return_value=0),
              patch.object(drives.subprocess, "Popen", side_effect=OSError("tunnel failed"))):
            sock.return_value.__enter__.return_value.getsockname.return_value = ("127.0.0.1", 1234)
            drives.exercise(self.lab, ("first", "second"), ["fake"], Mock())

    def test_gateway_bound_and_cleanup_on_failed_tunnel(self):
        for seconds, budget in [(3300, 1680), (300, 290)]:
            self.lab.reset_mock()
            with self.assertRaisesRegex(OSError, "tunnel failed"):
                self.launch(seconds)
            self.assertIn(f"timeout -k 10s {budget}s ", self.lab.call.call_args.args[-1])
            self.assertEqual(self.lab.cleanup.call_args_list[0], call("exec", "--kill", "123", "first"))
            self.assertEqual(self.lab.cleanup.call_count, 3)

    def test_no_unbounded_launch_or_invalid_cleanup_pid(self):
        with self.assertRaisesRegex(RuntimeError, "no time left"):
            self.launch(10)
        self.lab.call.assert_not_called()
        for pid in (1, -1, 2.3):
            with self.assertRaisesRegex(RuntimeError, "process ID"):
                self.launch(3300, pid)
        self.assertTrue(all(item.args[0] == "ssh" for item in self.lab.cleanup.call_args_list))


if __name__ == "__main__":
    unittest.main(verbosity=2)
