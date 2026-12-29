"""Cache budgets, safe admission, concurrent eviction and isolation by store."""

import concurrent.futures
import hashlib
import json
import os
import resource
import signal
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BINARY = Path(os.getenv("DRIFT_BIN", ROOT / "drift")).resolve()


def digest(data):
    return hashlib.sha256(data).hexdigest()


class CacheTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.src, self.store, self.cache = (self.root / n for n in ("src", "store", "cache"))
        self.src.mkdir()
        self.files = {f"h{i:03}": bytes([i]) * 4096 for i in range(32)}
        for name, data in self.files.items():
            (self.src / name).write_bytes(data)
        self.env = dict(os.environ, DRIFT_STORE=str(self.store), DRIFT_CACHE=str(self.cache))
        for name in ("AWS_ENDPOINT_URL_S3", "DRIFT_CACHE_BYTES", "DRIFT_S3_BRIDGE"):
            self.env.pop(name, None)
        self.base = self.cli("push", self.src).decode().strip()
        self.ns = self.cache / digest(f"\n{self.store.resolve()}".encode())

    def cli(self, *args, env=None, status=0, data=b""):
        p = subprocess.run(
            [BINARY, *args],
            check=False,
            input=data,
            capture_output=True,
            env=env or self.env,
            timeout=15,
        )
        self.assertEqual(p.returncode, status, (args, p.stderr))
        return p.stdout

    def usage(self, *args, env=None):
        return json.loads(self.cli("cache", *args, env=env))

    def test_oldest_first_and_namespace_isolation(self):
        self.assertEqual(self.usage()["objects"], 0)
        other = dict(self.env, AWS_ENDPOINT_URL_S3="http://unused.invalid")
        self.cli("prefetch", "main", env=other)
        self.cli("prefetch", "main")
        before = self.usage()
        self.assertEqual(before, self.usage(env=other))
        self.assertGreaterEqual(before["objects"], 3)
        oldest = self.ns / self.base
        os.utime(oldest, (1, 1))
        size = oldest.stat().st_size
        after = self.usage("--limit", str(before["bytes"] - 1))
        self.assertEqual(after["evicted"], 1)
        self.assertEqual(after["evicted_bytes"], size)
        self.assertEqual(after["bytes"], before["bytes"] - size)
        self.assertTrue(after["within_limit"])
        self.assertFalse(oldest.exists())
        self.assertEqual(self.usage("--limit", "0")["objects"], 0)
        self.assertEqual(self.usage(env=other), before)
        self.cli("verify", self.base)
        # Inspection is offline, even when scoped to an S3 prefix.
        remote = dict(self.env, DRIFT_STORE="s3://test/unused")
        self.assertEqual(self.usage(env=remote)["objects"], 0)

    def test_ignore_non_objects_and_protect_unverified_content(self):
        self.cli("prefetch", "main")
        outside = self.root / "outside"
        outside.write_bytes(b"important")
        (self.ns / digest(b"important")).symlink_to(outside)
        os.link(outside, self.ns / ("a" * 64))
        (self.ns / ("b" * 64)).mkdir()
        os.mkfifo(self.ns / ("c" * 64))
        (self.ns / "unrelated").write_bytes(b"leave")
        (self.ns / ("d" * 64)).write_bytes(b"unverified")
        with (self.ns / ("e" * 64)).open("wb") as oversized:
            oversized.truncate(1 << 33)
        usage = self.usage("--limit", "0")
        self.assertEqual(usage["protected"], 1)
        self.assertFalse(usage["within_limit"])
        self.assertEqual(usage["bytes"], len(b"unverified"))
        self.assertEqual(len(list(self.ns.iterdir())), 7)
        self.assertEqual(outside.read_bytes(), b"important")
        self.assertEqual(outside.stat().st_nlink, 2)

    def test_refuse_symlinked_namespace_and_unsafe_admission(self):
        self.usage()
        self.ns.rmdir()
        outside = self.root / "other-cache"
        outside.mkdir(mode=0o700)
        value = outside / digest(b"something")
        value.write_bytes(b"something")
        self.ns.symlink_to(outside, target_is_directory=True)
        self.cli("cache", "--limit", "0", status=1)
        self.assertEqual(value.read_bytes(), b"something")
        self.ns.unlink()
        self.ns.mkdir(mode=0o700)
        self.cli("prefetch", "main", "--metadata")
        data = self.files["h000"]
        entry = self.ns / digest(data)
        entry.symlink_to(value)
        self.assertEqual(self.cli("cat", "main", "h000"), data)
        self.assertTrue(entry.is_symlink())
        entry.unlink()
        os.link(value, entry)
        self.assertEqual(self.cli("cat", "main", "h000"), data)
        self.assertTrue(entry.samefile(value))
        entry.unlink()
        os.mkfifo(entry)
        self.assertEqual(self.cli("cat", "main", "h000"), data)
        self.assertTrue(entry.is_fifo())
        self.assertEqual(value.read_bytes(), b"something")

    def test_zero_budget_bypasses_existing_records_without_trimming(self):
        self.cli("prefetch", self.base)
        before = self.usage()
        env = dict(self.env, DRIFT_CACHE_BYTES="0")
        result = subprocess.run(
            [BINARY, "--stats", "cat", self.base, "h007"],
            env=env,
            check=True,
            capture_output=True,
            timeout=10,
        )
        self.assertEqual(result.stdout, self.files["h007"])
        self.assertEqual(json.loads(result.stderr)["cache_hits"], 0)
        self.assertEqual(self.usage(), before)
        self.usage("--limit", "0")
        self.assertEqual(self.cli("cat", self.base, "h001", env=env), self.files["h001"])
        self.assertEqual(self.usage()["bytes"], 0)

    def test_bound_existing_cache_and_reader_growth(self):
        self.cli("prefetch", "main")
        index = json.loads(self.cli("index", self.base))
        budget = 16384
        self.assertGreater(self.usage()["bytes"], budget)
        env = dict(self.env, DRIFT_CACHE_BYTES=str(budget))
        self.cli("index", self.base, env=env)
        self.assertLessEqual(self.usage()["bytes"], budget)
        requests = b"".join(struct.pack("<QQQ", i, 0, 2) for i in range(1, len(index)))
        output = self.cli("serve", self.base, env=env, data=requests)
        start = 80 + struct.unpack_from("<Q", output, 72)[0]
        expected = b"".join(struct.pack("<Q", 2) + chunk[:2] for chunk in self.files.values())
        self.assertEqual(output[start:], expected)
        self.assertLessEqual(self.usage()["bytes"], budget)
        self.assertGreater(self.usage()["objects"], 0)
        self.cli("prefetch", self.base, env=env)
        self.assertLessEqual(self.usage()["bytes"], budget)

    def test_interleaved_admissions_recount_a_changed_directory(self):
        # An idle reader must not reuse its old allowance after another
        # process consumes the remaining space.
        budget = 16384
        env = dict(self.env, DRIFT_CACHE_BYTES=str(budget))
        with subprocess.Popen(
            [BINARY, "serve", self.base],
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        ) as p:
            try:
                header = p.stdout.read(80)
                index = json.loads(p.stdout.read(struct.unpack_from("<Q", header, 72)[0]))
                for i in range(0, len(self.files), 4):
                    for j in range(i + 1, i + 4):
                        self.cli("cat", self.base, f"h{j:03}", env=env)
                    name = f"h{i:03}"
                    p.stdin.write(struct.pack("<QQQ", list(index).index(name), 0, 2))
                    p.stdin.flush()
                    reply = p.stdout.read(10)
                    self.assertEqual(reply, struct.pack("<Q", 2) + self.files[name][:2])
                    self.assertLessEqual(self.usage()["bytes"], budget)
                p.stdin.close()
                self.assertEqual(p.wait(timeout=5), 0)
            finally:
                if p.poll() is None:
                    p.kill()

    def test_empty_record_repaired_and_oversized_record_bypassed(self):
        self.cli("prefetch", self.base, "--metadata")
        commit = self.ns / self.base
        commit.write_bytes(b"")
        self.cli("index", self.base)
        self.assertEqual(digest(commit.read_bytes()), self.base)
        with commit.open("wb") as obj:
            obj.truncate(1 << 33)
        self.cli("index", self.base)
        self.assertEqual(commit.stat().st_size, 1 << 33)

    def test_repair_preserves_foreign_spelling_and_counts_other_objects(self):
        self.cli("prefetch", self.base, "--metadata")
        data = self.files["h000"]
        foreign = self.ns / digest(data).upper()
        foreign.write_bytes(b"leave")
        self.assertEqual(self.cli("cat", self.base, "h000"), data)
        self.assertEqual(foreign.read_bytes(), b"leave")
        foreign.unlink()
        entry = self.ns / digest(data)
        entry.write_bytes(b"")
        env = dict(self.env, DRIFT_CACHE_BYTES=str(len(data)))
        self.assertEqual(self.cli("cat", self.base, "h000", env=env), data)
        self.assertEqual(entry.read_bytes(), data)
        self.assertEqual(self.usage()["bytes"], len(data))

    def test_partial_staging_write_keeps_old_entry_and_recovers(self):
        self.cli("prefetch", self.base, "--metadata")
        data = self.files["h001"]
        entry = self.ns / digest(data)
        entry.write_bytes(b"?" * len(data))
        before = set(self.ns.iterdir())

        def limit_child():
            signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
            resource.setrlimit(resource.RLIMIT_FSIZE, (256, 256))

        result = subprocess.run(
            [BINARY, "cat", self.base, "h001"],
            env=self.env, preexec_fn=limit_child, capture_output=True, timeout=10, check=True,
        )
        self.assertEqual(result.stdout, data)
        self.assertEqual(entry.read_bytes(), b"?" * len(data))
        self.assertEqual(set(self.ns.iterdir()), before)
        self.assertEqual(self.cli("cat", self.base, "h001"), data)
        self.assertEqual(entry.read_bytes(), data)

    def test_racing_readers_and_trimmers(self):
        env = dict(self.env, DRIFT_CACHE_BYTES="20000")
        self.cli("prefetch", "main")

        def activity(i):
            if i % 4 == 0:
                self.usage("--limit", "0")
            else:
                name = f"h{i % 32:03}"
                self.assertEqual(self.cli("cat", "main", name, env=env), self.files[name])

        with concurrent.futures.ThreadPoolExecutor(8) as pool:
            list(pool.map(activity, range(64)))
        self.assertLessEqual(self.usage()["bytes"], 20000)
        self.cli("verify", "main")

    def test_reject_invalid_limits_and_missing_cache(self):
        self.cli("prefetch", self.base)
        before = self.usage()
        self.cli("cache", "--limit", "-1", status=1)
        self.cli("cache", "--limit", str(2**64), status=1)
        self.cli("index", self.base, "--limit", "10", status=1)
        self.cli("cache", env=dict(self.env, DRIFT_CACHE=""), status=1)
        self.cli("cat", self.base, "h002", env=dict(self.env, DRIFT_CACHE_BYTES="bad"), status=1)
        self.assertEqual(self.usage(), before)


if __name__ == "__main__":
    unittest.main(verbosity=2)
