"""Run the working-folder Boat exercise locally with disposable clients and a Mac test home."""

import contextlib
import io
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT)]
import astra
import astra_auth
import astra_gateway
import boat_working


@unittest.skipUnless(sys.platform == "darwin" and os.environ.get("DRIFT_BIN"), "Mac with Blood reader")
class Working(unittest.TestCase):
    def shell(self, vm, text, *, log, timeout):
        env = {"HOME": str(vm), "PATH": os.environ["PATH"], "TMPDIR": str(vm)}
        subprocess.run(["/bin/bash", "-c", "set -euo pipefail; umask 077; " + text],
                       cwd=vm, env=env, timeout=timeout, check=True)

        # Publish through a second client only after the named step has succeeded.
        if log == self.change_after:
            with contextlib.closing(astra.Gateway(self.url, self.worker)) as peer:
                peer.json("apply", {"branch": "main", "base": peer.head("main"),
                                    "message": "concurrent project edit", "ops": [self.change]})

    def handoff(self, *, change_after=None, change=None):
        self.change_after = change_after
        self.change = change
        with tempfile.TemporaryDirectory(dir="/private/tmp") as scratch:
            root = Path(scratch)
            guests = [root / "agent-a", root / "agent-b"]
            binary = Path(os.environ["DRIFT_BIN"]).resolve(strict=True)
            for vm in guests:
                vm.mkdir()
                (vm / "scripts").symlink_to(ROOT / "scripts")
                (vm / "drift").symlink_to(binary)
            store = guests[0] / "live-objects"
            auth = str(root / "users.json")
            tokens = root / "private"
            with contextlib.redirect_stdout(io.StringIO()):
                cmds = [["init"]] + [["add", "--name", role, "--branch", "main", "--subtree", "Shared"]
                                     for role in ("agent-a", "desktop", "worker")]
                for cmd in cmds:
                    self.assertEqual(astra_auth.main([*cmd, "--auth-file", auth,
                                                      "--output-dir", str(tokens)]), 0)
            opts = astra_gateway.options([
                "--bin", str(binary), "--auth-file", auth, "--port", "0", "--init",
                "--store", str(store), "--state", str(root / "stage"),
            ])
            with astra_gateway.serve(opts) as server:
                thread = threading.Thread(target=server.serve_forever, args=(0.05,))
                thread.start()
                try:
                    self.url = f"http://127.0.0.1:{server.server_port}"
                    self.worker = tokens / "worker.token"
                    desktop = (tokens / "desktop.token").read_text().strip()
                    return boat_working.exercise(self, guests, self.url, desktop, str(tokens))
                finally:
                    server.shutdown()
                    thread.join(5)
                    self.assertFalse(thread.is_alive())

    def test_offline_edit_and_reopen(self):
        result = self.handoff()
        self.assertTrue(result["relaunched"] and result["both_directions"])
        print(result)

    def test_renamed_cloud_file_keeps_deferred_count_but_breaks_handoff(self):
        with self.assertRaisesRegex(RuntimeError, "deferred asset"):
            self.handoff(change_after="working-peer.log", change={
                "op": "rename", "path": "Shared/Working/cloud.bin", "to": "Shared/Working/other.bin",
            })

    def test_peer_deletes_offline_edit_during_final_check(self):
        with self.assertRaisesRegex(RuntimeError, "branch advanced"):
            self.handoff(change_after="working-check.log", change={
                "op": "delete", "path": "Shared/Working/offline.txt",
            })


if __name__ == "__main__":
    unittest.main(verbosity=2)
