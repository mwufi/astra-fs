"""Approve the exact tested head and prevent incomplete or off-lineage publications."""

import concurrent.futures
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BIN = Path(os.getenv("DRIFT_BIN", ROOT / "drift")).resolve(strict=True)


class Promote(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        self.store = self.work / "store"
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("DRIFT_")}
        self.env.update(DRIFT_STORE=str(self.store), DRIFT_CACHE=str(self.work / "cache"))
        self.src = self.work / "src"
        self.src.mkdir()
        (self.src / "server").write_text("v1")
        (self.src / "client").write_text("v1 v2 v3")
        self.base = self.cli("push", self.src)
        self.cli("fork", self.base, "review")

    def command(self, *args):
        return subprocess.run(
            [BIN, *args], env=self.env, capture_output=True, text=True, timeout=45
        )

    def cli(self, *args, status=0):
        p = self.command(*args)
        self.assertEqual(p.returncode, status, (args, p.stderr))
        return p.stdout.strip()

    def replace(self, branch, path, content, base=None):
        proposal = self.work / "edit"
        proposal.write_text(content)
        return self.cli("replace", path, proposal, "--base", base or self.base, "-b", branch)

    def stage(self, client):
        self.cli("fork", self.base, "server")
        self.cli("fork", self.base, "client")
        server = self.replace("server", "server", "v2")
        consumer = self.replace("client", "client", client)
        plan = self.work / "plan.json"
        plan.write_text(
            json.dumps(
                {
                    "v": 1,
                    "proposals": [
                        {"id": server, "paths": ["server"]},
                        {"id": consumer, "paths": ["client"]},
                    ],
                }
            )
        )
        return self.cli("integrate", plan, "-b", "review", "--base", self.base), consumer

    def test_exact_tested_id_moves_once_and_keeps_first_parent_cursor(self):
        accepted, _ = self.stage("v1 v2")
        self.assertIn(
            self.cli("cat", accepted, "server"), self.cli("cat", accepted, "client").split()
        )
        args = ("promote", accepted, "--base", self.base)
        before = set(self.store.rglob("*"))
        preview = self.command("--stats", *args, "--dry-run")
        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertEqual(
            json.loads(preview.stdout),
            dict(status="clean", base=self.base, candidate=accepted, verified_commits=4),
        )
        self.assertEqual(json.loads(preview.stderr)["puts"], 0)
        self.assertEqual(set(self.store.rglob("*")), before)
        self.assertEqual(self.cli("head", "main"), self.base)
        # Another edit on the review branch must not hitch a ride.
        self.replace("review", "client", "v1", accepted)
        self.assertNotEqual(self.cli("head", "review"), accepted)
        before = set(self.store.rglob("*"))
        moved = self.command("--stats", *args)
        self.assertEqual(moved.returncode, 0, moved.stderr)
        self.assertEqual(moved.stdout.strip(), accepted)
        stats = json.loads(moved.stderr)
        self.assertEqual((stats["puts"], stats["put_bytes"], stats["cache_hits"]), (1, 64, 0))
        self.assertEqual(set(self.store.rglob("*")), before)
        self.assertEqual(self.cli("head", "main"), accepted)
        self.assertEqual(self.cli("cat", "main", "client"), "v1 v2")
        page = json.loads(self.cli("changes", "main", "--since", self.base))
        self.assertEqual((page["cursor"], len(page["commits"])), (accepted, 2))
        self.cli(*args, status=3)
        self.assertEqual(json.loads(self.cli("verify", accepted, "--history"))["commits"], 5)

    def test_only_explicit_ids_and_expected_base(self):
        candidate = self.replace("review", "server", "v2")
        for args in [
            ("review", "--base", self.base),
            (candidate,),
            (candidate, "--base", self.base, "--only", "client"),
            (candidate, "--base", self.base, "--allow-path", "client"),
            ("short", "--base", self.base),
        ]:
            self.cli("promote", *args, status=1)
        self.cli("promote", self.base, "--base", self.base, status=3)
        self.cli("promote", candidate, "--base", self.base, "-b", "absent", status=3)
        self.assertEqual(self.cli("head", "main"), self.base)
        self.cli("promote", candidate, "--base", self.base, "--dry-run")
        current = self.replace("main", "client", "v1")
        self.cli("promote", candidate, "--base", self.base, status=3)
        self.cli("promote", candidate, "--base", current, status=3)
        self.cli("promote", self.base, "--base", current, status=3)
        self.assertEqual(self.cli("head", "main"), current)

    def test_reject_base_only_reachable_through_second_parent(self):
        candidate = self.replace("review", "server", "v2")
        current = self.replace("main", "client", "v1")
        merged = self.cli("merge", current, "--base", candidate, "-b", "review")
        self.cli("verify", merged, "--history")
        self.cli("promote", merged, "--base", current, status=3)
        self.assertEqual(self.cli("head", "main"), current)

    def test_corrupt_proposal_or_payload_fails_closed_even_with_hot_cache(self):
        candidate, child = self.stage("v1 v2")
        self.cli("prefetch", candidate)
        self.cli("prefetch", child)
        pack = json.loads(self.cli("stat", candidate, "client"))["client"]["chunks"][0][2]
        for kind, digest in [("commits", child), ("packs", pack), ("commits", self.base)]:
            path = self.store / kind / digest[:2] / digest
            original = path.read_bytes()
            path.write_bytes(b"x" * len(original))
            for extra in [[], ["--dry-run"]]:
                self.cli("promote", candidate, "--base", self.base, *extra, status=1)
                self.assertEqual(self.cli("head", "main"), self.base)
            path.write_bytes(original)
        self.assertEqual(self.cli("promote", candidate, "--base", self.base), candidate)

    def test_one_winning_promotion_in_a_race(self):
        proposals = []
        for i in range(8):
            name = f"try-{i}"
            self.cli("fork", self.base, name)
            proposals.append(self.replace(name, "server", f"trial {i}"))
        with concurrent.futures.ThreadPoolExecutor(8) as pool:
            results = list(
                pool.map(lambda pin: self.command("promote", pin, "--base", self.base), proposals)
            )
        self.assertEqual(sorted(p.returncode for p in results), [0] + [3] * 7)
        winner = next(p.stdout.strip() for p in results if not p.returncode)
        self.assertIn(winner, proposals)
        self.assertEqual(self.cli("head", "main"), winner)
        self.assertEqual(json.loads(self.cli("verify", winner, "--history"))["commits"], 2)


if __name__ == "__main__":
    unittest.main()
