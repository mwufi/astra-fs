"""Run python3 -IB tests/test_agent_worktree.py ./drift with a local native build."""

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

BINARY = Path(os.getenv("DRIFT_BIN", "./drift")).resolve()
SCRIPT = Path(__file__).resolve().parents[1] / "examples/agent-worktree/demo.py"
EDIT = "packages/weather/forecast.txt"
README = "packages/weather/README.md"


class AgentWorktree(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.root = self.home / "private job"
        self.state = self.root / "private"
        self.work = self.root / "work"
        self.env = dict(PATH=os.defpath, HOME=str(self.home), TMPDIR=str(self.home),
                        GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")

    def example(self, action, *args, status=0, dest=None):
        # Neither a surrounding worktree nor inherited store settings belong to the task.
        trap = self.home / "ambient"
        env = dict(self.env, GIT_DIR=str(trap), DRIFT_STORE=str(trap), DRIFT_CACHE=str(trap))
        p = subprocess.run([sys.executable, "-IB", SCRIPT, action, dest or self.root,
                            "--bin", BINARY, *args], capture_output=True, env=env, timeout=60)
        self.assertEqual(p.returncode, status, (p.stdout, p.stderr))
        self.assertFalse(trap.exists())
        return json.loads(p.stdout) if p.stdout else p.stderr.decode()

    def cli(self, *args):
        return subprocess.check_output([BINARY, "--store", self.root / "store", *args],
                                       env=self.env, timeout=30)

    def git(self, *args):
        return subprocess.check_output(
            ["git", "-C", self.work, "--git-dir", self.state / "repo.git", "--work-tree", self.work,
             "-c", "user.name=agent", "-c", "user.email=agent@example.invalid", *args],
            env=self.env, timeout=20,
        )

    def test_only_one_folder_and_one_committed_edit(self):
        result = self.example("demo")
        self.assertEqual(result["status"], "published")
        manifest = self.state / "manifest.json"
        task = json.loads(manifest.read_bytes())
        self.assertEqual(stat.S_IMODE(manifest.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o700)
        self.assertEqual(task["paths"], sorted([EDIT, README]))
        self.assertEqual({str(p.relative_to(self.work)) for p in self.work.rglob("*")},
                         {"packages", "packages/weather", EDIT, README})
        self.assertEqual(task["checkout"]["gets"], 3)
        self.assertEqual(task["checkout"]["get_bytes"] - task["planning"]["get_bytes"], 30)
        self.assertLessEqual(task["checkout"]["get_bytes"], task["budget"]["get_bytes"])
        self.assertEqual(self.git("status", "--porcelain"), b"")
        self.git("fsck", "--strict", "--full", "--no-progress")
        self.assertEqual(self.git("show", task["git_base"] + ":" + EDIT), b"Cloudy\n")
        self.assertEqual(self.git("show", "HEAD:" + EDIT), b"Sunny\n")
        self.assertEqual(self.cli("head", "main").decode().strip(), result["commit"])
        self.assertEqual(self.cli("cat", "main", EDIT), b"Sunny\n")
        original = json.loads(self.cli("index", task["pin"]))
        final = json.loads(self.cli("index", "main"))
        self.assertEqual(final["unused.bin"]["size"], 2 << 20)
        self.assertNotEqual(final.pop(EDIT), original.pop(EDIT))
        self.assertEqual(final, original)
        self.cli("verify", result["commit"])

    def test_granted_mode_never_seeds_and_cannot_publish_a_local_task(self):
        self.assertIn("separate grants", self.example("demo", "--r2", status=2))
        self.assertFalse(self.root.exists())
        original = self.example("start")
        self.assertIn("does not match", self.example("publish", "--r2", status=1))
        self.assertEqual(self.cli("head", "main").decode().strip(), original["pin"])

    def test_peer_wins_and_retry_keeps_the_original_pin(self):
        result = self.example("demo", "--peer", status=3)
        self.assertEqual(result["status"], "conflict")
        winner = self.cli("head", "main")
        self.assertEqual(self.cli("cat", "main", EDIT), b"Rain\n")
        self.assertEqual(self.cli("cat", result["pin"], EDIT), b"Cloudy\n")
        self.assertEqual(self.git("show", "HEAD:" + EDIT), b"Sunny\n")
        self.assertEqual(self.example("publish", status=3), result)
        self.assertEqual(self.cli("head", "main"), winner)

    def test_checkout_budget_precedes_git_and_is_repeatable(self):
        denied = self.home / "denied"
        report = self.example("start", "--max-get-bytes", "1", dest=denied, status=3)
        self.assertEqual(report["exceeded"], ["get_bytes"])
        self.assertFalse((denied / "work").exists())
        self.assertEqual(list((denied / "private").iterdir()), [])
        exact = self.example("start", "--max-get-bytes", str(report["cold_total"]["get_bytes"]))
        self.assertEqual(exact["checkout"], report["cold_total"])

    def test_manual_handoff_requires_a_clean_committed_blob(self):
        original = self.example("start")
        data = b"\x00sun\xff\r\n"
        (self.work / EDIT).write_bytes(data)
        self.assertIn("commit", self.example("publish", status=1))
        self.git("add", "--", EDIT)
        self.git("commit", "-qm", "Edit")
        self.assertEqual(self.cli("head", "main").decode().strip(), original["pin"])
        self.assertEqual(self.example("publish")["status"], "published")
        self.assertEqual(self.cli("cat", "main", EDIT), data)

    def test_reject_committed_link_or_additional_change(self):
        original = self.example("start")
        target = self.work / EDIT
        target.unlink()
        target.symlink_to("README.md")
        self.git("commit", "-qam", "Link")
        self.assertIn("regular file", self.example("publish", status=1))
        target.unlink()
        target.write_text("agent edit")
        (self.work / README).write_text("extra edit")
        self.git("commit", "-qam", "Both")
        self.assertIn("regular file", self.example("publish", status=1))
        self.assertEqual(self.cli("head", "main").decode().strip(), original["pin"])


if __name__ == "__main__":
    if len(sys.argv) > 1 and not sys.argv[1].startswith("-"):
        BINARY = Path(sys.argv.pop(1)).resolve()
    unittest.main(verbosity=2)
