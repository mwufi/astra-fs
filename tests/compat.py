"""Black-box tests for the native binary and the original independent Python codec."""

import concurrent.futures
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE / "reference"))
from driftfs.repo import Repo
from driftfs.layout import key

DEFAULT = HERE / "drift"
BINARY = Path(os.getenv("DRIFT_BIN", str(DEFAULT))).resolve(strict=True)


class Interop(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = Path(td.name)
        self.src = self.tmp / "src"
        self.src.mkdir()
        self.store = self.tmp / "objects"
        self.env = os.environ.copy()
        self.env.pop("DRIFT_CACHE", None)
        self.env["DRIFT_STORE"] = str(self.store)

    def cli(self, *args, status=0):
        result = subprocess.run([BINARY, *args], capture_output=True, env=self.env, timeout=40)
        self.assertEqual(result.returncode, status, (args, result.stderr))
        return result.stdout

    def snapshot(self):
        return self.cli("push", self.src).decode().strip()

    def stats(self, *args):
        result = subprocess.run(
            [BINARY, "--stats", *args], env=self.env, capture_output=True, timeout=40
        )
        self.assertEqual(result.returncode, 0, (args, result.stderr))
        return result.stdout, json.loads(result.stderr.splitlines()[-1])

    def test_one_file_update_and_sparse_cold_read(self):
        # Force multiple metadata pages and multiple packs. One page changes.
        for n in range(1050):
            (self.src / f"f{n:04d}").write_bytes(n.to_bytes(4, "little") * 1024)
        base = self.snapshot()
        old = Repo(self.store).snapshot()
        self.assertGreater(len(old.commit["pages"]), 1)
        raw, counts = self.stats("cat", base, "f0012", "--offset", "1", "--length", "8")
        self.assertEqual(raw, (self.src / "f0012").read_bytes()[1:9])
        self.assertEqual(counts["gets"], 3)
        # A fork through a branch needs one read, then a single reference write.
        _, fork = self.stats("fork", "main", "worker")
        self.assertEqual((fork["gets"], fork["puts"], fork["put_bytes"]), (1, 1, 64))
        change = self.tmp / "edit"
        change.write_bytes(b"Z" * 4096)
        _, write = self.stats("replace", "f0012", change, "--base", base, "-b", "worker")
        self.assertEqual((write["gets"], write["puts"]), (3, 4))
        after = Repo(self.store).snapshot("worker")
        self.assertEqual(len(old.commit["pages"]), len(after.commit["pages"]))
        self.assertEqual(sum(a != b for a, b in zip(old.commit["pages"], after.commit["pages"])), 1)
        self.assertEqual(after.read("f0012"), change.read_bytes())
        self.assertEqual(old.read("f0012"), (self.src / "f0012").read_bytes())
        self.assertEqual(old.entry("f0013"), after.entry("f0013"))

    def test_verified_frames_and_warm_cache(self):
        data = hashlib.shake_256(b"distinct frames").digest(1 << 20)
        (self.src / "asset").write_bytes(data)
        base = self.snapshot()
        self.env["DRIFT_CACHE"] = str(self.tmp / "private")
        self.cli("prefetch", base, "--metadata")
        for offset, expected_size in [(131068, 262144), (131069, 0)]:
            body, read = self.stats("cat", base, "asset", "--offset", str(offset), "--length", "9")
            self.assertEqual(body, data[offset : offset + 9])
            self.assertEqual(read["get_bytes"], expected_size)
        self.cli("prefetch", "main")
        _, counts = self.stats("checkout", "main", self.tmp / "warm")
        self.assertEqual((counts["gets"], counts["get_bytes"]), (1, 64))
        _, counts = self.stats("checkout", base, self.tmp / "pinned")
        self.assertEqual((counts["gets"], counts["get_bytes"]), (0, 0))

    def test_reject_misplaced_options_before_publication(self):
        (self.src / "hidden").write_bytes(b"x")
        self.cli("push", self.src, "--metadata", status=1)
        self.cli("push", self.src, "--only", "hidden", status=1)
        self.assertFalse((self.store / "refs/main").exists())
        base = self.snapshot()
        self.cli("replace", "hidden", self.src / "hidden", status=1)
        self.cli("merge", "main", "--base", base, "--length", "1", status=1)
        self.assertEqual(self.cli("head", "main").decode().strip(), base)

    def test_blood_to_python_and_back(self):
        (self.src / "子").mkdir()
        (self.src / "子/☕.txt").write_text("héllo\n")
        (self.src / "empty").touch()
        (self.src / "link").symlink_to("子/☕.txt")
        asset = self.src / "data"
        raw = hashlib.shake_256(b"driftfs chunk test v1").digest(10 << 20)
        asset.write_bytes(raw)
        asset.chmod(0o751)
        before = self.snapshot()
        py = Repo(self.store)
        view = py.snapshot()
        self.assertEqual(before, view.id)
        self.assertEqual(view.verify(), len(raw) + 7)
        self.assertEqual(view.read("data"), raw)
        self.assertEqual(
            [c[1] for c in view.entry("data")["chunks"]],
            [1163928, 1904592, 3248484, 2713595, 1455161],
        )
        asset.write_bytes(b"x" + raw)
        newer = py.push("main", self.src, before)
        self.assertEqual(json.loads(self.cli("index", "main")), newer.entries)
        self.assertEqual(
            self.cli("cat", "main", "data", "--offset", "1163927", "--length", "12"),
            (b"x" + raw)[1163927:1163939],
        )
        self.assertEqual(self.cli("cat", "main", "empty"), b"")
        self.assertEqual(self.cli("cat", "main", "data", "--offset", "9999999999"), b"")
        self.cli("verify", newer.id)
        tree = self.tmp / "copy"
        self.cli("checkout", newer.id, tree)
        self.assertEqual((tree / "data").read_bytes(), b"x" + raw)
        self.assertEqual((tree / "data").stat().st_mode & 0o777, 0o751)
        self.assertEqual((tree / "data").stat().st_mtime_ns, asset.stat().st_mtime_ns)
        self.assertEqual(os.readlink(tree / "link"), "子/☕.txt")
        self.cli("checkout", "main", tree, status=1)
        self.assertEqual((tree / "link").read_text(), "héllo\n")

    def test_three_way_merge_conflict_and_undo(self):
        for name in ["x", "y"]:
            (self.src / name).write_text("initial")
        base = self.snapshot()
        self.cli("fork", "main", "agent")
        self.cli("fork", "main", "competing")
        edit = self.tmp / "new"
        edit.write_text("one")
        agent = self.cli("replace", "x", edit, "--base", base, "-b", "agent").strip()
        edit.write_text("two")
        self.cli("replace", "x", edit, "--base", base, "-b", "competing")
        main = self.cli("replace", "y", edit, "--base", base).strip()
        self.cli("replace", "x", edit, "--base", base, status=3)
        merged = self.cli("merge", agent, "--base", main).strip()
        self.assertEqual(self.cli("cat", "main", "x"), b"one")
        self.assertEqual(self.cli("cat", "main", "y"), b"two")
        self.assertEqual(self.cli("diff", "main", agent), b'M "y"\n')
        self.cli("merge", "competing", "--base", merged, status=3)
        self.assertEqual(self.cli("head", "main").strip(), merged)
        restored = self.cli("revert", base, "--base", merged).strip()
        self.assertNotEqual(restored, base.encode())
        self.assertEqual(self.cli("diff", restored, base), b"")
        py = Repo(self.store)
        self.assertEqual(
            py.snapshot(merged.decode()).commit["parents"], [main.decode(), agent.decode()]
        )

    def test_concurrent_stale_writers(self):
        (self.src / "file").write_text("old")
        base = self.snapshot()

        def publish(i):
            data = self.tmp / str(i)
            data.write_text(f"edit {i}")
            return subprocess.run(
                [BINARY, "replace", "file", data, "--base", base],
                env=self.env,
                capture_output=True,
                timeout=30,
            ).returncode

        with concurrent.futures.ThreadPoolExecutor(8) as pool:
            codes = list(pool.map(publish, range(8)))
        self.assertEqual(sorted(codes), [0] + [3] * 7)
        self.cli("verify", "main")

    def test_corruption_cache_repair_and_failed_checkout_cleanup(self):
        (self.src / "q").write_bytes(b"abc")
        (self.src / "w").write_bytes(b"def")
        self.snapshot()
        self.env["DRIFT_CACHE"] = str(self.tmp / "cache")
        self.cli("prefetch", "main")
        loc = Repo(self.store).snapshot().entry("q")["chunks"][0]
        digest = loc[2]
        cached = next((self.tmp / "cache").rglob(digest))
        cached.write_bytes(b"broken")
        self.assertEqual(self.cli("cat", "main", "q"), b"abc")
        self.assertEqual(hashlib.sha256(cached.read_bytes()).hexdigest(), digest)
        (self.store / key("packs", digest)).write_bytes(b"broken")
        self.cli("verify", "main", status=1)
        self.env.pop("DRIFT_CACHE")
        self.cli("checkout", "main", self.tmp / "failed", status=1)
        self.assertFalse((self.tmp / "failed").exists())

    def test_partial_checkout_and_paths(self):
        (self.src / "a").mkdir()
        (self.src / "a/.env").write_text("hello")
        (self.src / "omit").touch()
        self.snapshot()
        out = self.tmp / "subset"
        self.cli("checkout", "main", out, "--only", "a")
        self.assertEqual((out / "a/.env").read_text(), "hello")
        self.assertFalse((out / "omit").exists())
        self.cli("cat", "main", "../refs/main", status=1)
        self.cli("fork", "main", "../unsafe", status=1)
        self.cli("push", self.tmp, "-b", "nested", status=1)
        self.cli("checkout", "main", self.store / "bad", status=1)
        (self.src / "escape").symlink_to("../outside")
        self.cli("push", self.src, "-b", "bad", status=1)
        self.assertFalse((self.store / "refs/bad").exists())

    def test_spool_rejects_unknown_clean_locators(self):
        (self.src / "name").write_text("stable")
        base = self.snapshot()
        spool = self.tmp / "spool"
        spool.mkdir(mode=0o700)
        entries = json.loads(self.cli("index", base))
        entries["name"]["chunks"][0][2] = "a" * 64
        (spool / "pending.json").write_text(
            json.dumps({"base": base, "entries": entries, "dirty": {}})
        )
        self.cli("seal", "main", spool, status=1)
        self.assertEqual(self.cli("head", "main").decode().strip(), base)


if __name__ == "__main__":
    unittest.main(verbosity=2)
