"""Exercise the cloud media handoff locally with a private test mount and disposable data."""

from __future__ import annotations

import hashlib
import json
import os
import platform
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPTS = HERE.parents[1] / "scripts"
sys.path[:0] = [str(SCRIPTS), str(SCRIPTS / "media_lab"), str(HERE.parent / "Tests")]
import drive_probe
import generate
from test_workspace_api import gateway

LIVE = "--mount" in sys.argv and sys.platform == "darwin"
if "--mount" in sys.argv:
    sys.argv.remove("--mount")


@unittest.skipUnless(LIVE, "Requires a writable macOS test mount")
class Handoff(unittest.TestCase):
    def test_real_movie_and_conditional_moves(self):
        with tempfile.TemporaryDirectory(prefix="astra-handoff-") as folder:
            home = Path(folder).resolve()
            env = {
                "HOME": str(home), "CFFIXED_USER_HOME": str(home), "TMPDIR": str(home),
                "PATH": os.environ["PATH"], "LANG": "en_US.UTF-8", "NO_PROXY": "127.0.0.1,localhost",
            }

            def run(*command):
                proc = subprocess.run(
                    command, check=False, text=True, cwd=home, env=env, timeout=180,
                    stdin=subprocess.DEVNULL, capture_output=True,
                )
                if proc.returncode:
                    self.fail(proc.stderr[-800:])
                return proc.stdout.strip()

            tools = home / "tools"
            tools.mkdir(mode=0o700)
            run(
                "xcrun", "swiftc", "-parse-as-library", "-warnings-as-errors", "-target",
                f"{platform.machine()}-apple-macosx14.0", HERE / "Seek.swift", "-o", tools / "file-seek",
            )
            drive_probe.build_provider(tools / "provider")
            movie = home / "Tide.mp4"
            proof, _ = generate.generate(movie, 64 << 20)
            with gateway(home, env, max_upload=96 << 20) as port:
                origin = f"http://127.0.0.1:{port}"
                for role in ("desktop", "editor"):
                    run(
                        sys.executable, "-IB", SCRIPTS / "astra_auth.py", "add", "--name", role,
                        "--branch", "handoff", "--subtree", "Movies", "--auth-file", "clients.json",
                        "--output-dir", "tokens",
                    )
                env.update(ASTRA_URL=origin, ASTRA_BRANCH="handoff",
                           ASTRA_TOKEN_FILE=str(home / "tokens/agent.token"))

                def cli(*args):
                    return run(sys.executable, "-IB", SCRIPTS / "astra.py", *args)

                def sync():
                    run(
                        sys.executable, "-IB", SCRIPTS / "astra_sync.py", "work",
                        "--branch", "handoff", "--subtree", "Movies", "--state-dir", str(home / "state-sync"),
                        "--max-file-bytes", "4096", "--once",
                    )
                    self.assertFalse((home / "work/Tide.mp4").exists())

                movie_path = drive_probe.MOVIE
                cli("fork", "handoff", "--base", cli("head", "main"))
                env["ASTRA_TOKEN_FILE"] = str(home / "tokens/editor.token")
                pin = cli("push", movie, movie_path, "--base", cli("head"))
                sync()
                notes = home / "work/Notes"
                actions = []

                def peer(action):
                    actions.append(action)
                    if action == "check-patch":
                        self.assertEqual(
                            cli("get", movie_path, "--offset", str(proof["file_bytes"] - 64),
                                "--length", "12", "--max-bytes", "12"),
                            "ASTRA-DRIVE!",
                        )
                    elif action == "sync-agent":
                        sync()
                        self.assertEqual((notes / "draft.txt").read_bytes(), b"from mac\n")
                        (notes / "draft.txt").write_bytes(b"from boat\n")
                        sync()
                        (notes / "draft.txt").rename(notes / "review.txt")
                        sync()
                    elif action == "sync-reply":
                        base = cli("head")
                        sync()
                        self.assertEqual((notes / "reply.txt").read_bytes(), b"from provider\n")
                        self.assertFalse((notes / "review.txt").exists())
                        (home / "accepted").write_bytes(b"accepted\n")
                        cli("push", "accepted", "Movies/Notes/finished.txt", "--move-from",
                            "Movies/Notes/reply.txt", "--base", base)
                        sync()
                        self.assertEqual((notes / "finished.txt").read_bytes(), b"accepted\n")
                        self.assertFalse((notes / "reply.txt").exists())
                    elif action == "sync-deletion":
                        sync()
                        self.assertFalse(notes.exists())
                    else:
                        self.fail("Unknown peer action")

                credential = (home / "tokens/desktop.token").read_text().strip()
                report = drive_probe.check_drive(origin, credential, proof, pin, home, peer)
                self.assertEqual(actions, ["check-patch", "sync-agent", "sync-reply", "sync-deletion"])
                self.assertEqual(report["provider"]["page"], proof["provider_page"])
                self.assertEqual(cli("head"), report["history_tip"])
                self.assertEqual(report["meter"]["whole_files"], 0)
                print(json.dumps(report, sort_keys=True))
                # Only the isolated fixture verifies the entire restored original.
                cli("get", movie_path, "--max-bytes", str(proof["file_bytes"]), "-o", "restored")
                with (home / "restored").open("rb") as stream:
                    digest = hashlib.sha256()
                    while block := stream.read(1 << 20):
                        digest.update(block)
                self.assertEqual(digest.hexdigest(), proof["sha256"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
