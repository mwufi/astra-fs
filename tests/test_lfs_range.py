"""Offline native LFS range tests. Set DRIFT_BIN and add --report for byte costs."""

from hashlib import sha256, shake_256
import json
import os
from pathlib import Path
import shlex
import stat
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "examples/lfs-range/read.py"
DRIFT = Path(os.getenv("DRIFT_BIN", "./drift")).resolve()
SIZE = 16 << 20
FRAME = 128 << 10
REPORT = "--report" in sys.argv
VERSION = "version https://git-lfs.github.com/spec/v1"


def pointer(oid, size=SIZE):
    return f"{VERSION}\noid sha256:{oid}\nsize {size}\n".encode()


def path(oid):
    return f"lfs/{oid[:2]}/{oid[2:4]}/{oid}"


class LFSRange(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        root = cls.root = Path(tmp.name).resolve()
        src, cls.store = root / "asset seed", root / "store"
        cls.env = dict(PATH=os.defpath, HOME=str(root), TMPDIR=str(root))

        def drift(*args):
            return subprocess.check_output([DRIFT, "--store", cls.store, *args],
                                           env=cls.env, timeout=60)

        cls.data = shake_256(b"driftfs chunk test v1").digest(SIZE)
        cls.oid = sha256(cls.data).hexdigest()
        asset = src / path(cls.oid)
        asset.parent.mkdir(parents=True)
        asset.write_bytes(cls.data)
        for item in [*src.rglob("*"), src]:
            item.chmod(0o700 if item.is_dir() else 0o600)
            os.utime(item, (1_700_000_000, 1_700_000_000))
        cls.pin = drift("push", src).decode().strip()
        cls.chunks = json.loads(drift("stat", cls.pin, path(cls.oid)))[path(cls.oid)]["chunks"]
        # Independently account for both uncached reads of the actual stored metadata.
        commit = cls.store / "commits" / cls.pin[:2] / cls.pin
        page_id = json.loads(commit.read_bytes())["pages"][0][1]
        page = cls.store / "pages" / page_id[:2] / page_id
        cls.meta = 2 * (commit.stat().st_size + page.stat().st_size)

        # Advance main with a wrong mapping of identical size, a link and a small mismatch.
        cls.wrong = sha256(b"wrong multi-chunk identity").hexdigest()
        wrong = src / path(cls.wrong)
        wrong.parent.mkdir(parents=True, exist_ok=True)
        asset.rename(wrong)
        asset.symlink_to("local-target")
        cls.small = sha256(b"abc").hexdigest()
        small = src / path(cls.small)
        small.parent.mkdir(parents=True, exist_ok=True)
        small.write_bytes(b"def")
        cls.later = drift("push", src, "--base", cls.pin).decode().strip()
        wrong.unlink()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=self.root)
        self.addCleanup(tmp.cleanup)
        self.job = Path(tmp.name)
        self.pointer = self.job / "fixture.pointer"
        self.pointer.write_bytes(pointer(self.oid))
        self.out = self.job / "new excerpt.bin"

    def cli(self, offset=0, length=4096, *, pin=None, store=None, output=None,
            binary=DRIFT, extra=(), fail=False):
        trap = self.job / "ambient"
        env = dict(self.env, DRIFT_STORE=str(trap), DRIFT_CACHE=str(trap), GIT_DIR=str(trap),
                   ASTRA_LFS_STORE=str(trap))
        dest = self.out if output is None else output
        result = subprocess.run(
            [sys.executable, "-IB", SCRIPT, self.pointer, "--bin", binary, "--store", store or self.store,
             "--commit", pin or self.pin, "--offset", str(offset), "--length", str(length),
             "-o", dest, *extra], env=env, capture_output=True, timeout=60,
        )
        self.assertFalse(trap.exists())
        self.assertFalse(list(self.job.glob(".astra-part-*")))
        if fail:
            self.assertNotEqual(result.returncode, 0, result.stdout)
            self.assertFalse(result.stdout)
            self.assertTrue(result.stderr)
            self.assertNotIn(b"Traceback", result.stderr)
            if output is None:
                self.assertFalse(os.path.lexists(self.out))
            return result.stderr
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(result.stderr)
        return json.loads(result.stdout)

    def test_exact_native_costs_and_bytes_at_the_old_pin(self):
        self.assertNotEqual(self.pin, self.later)
        boundary = self.chunks[0][1]
        self.assertGreater(boundary, 2 * FRAME)
        rows = []
        for offset, length, gets, fetched in [
            (0, 4096, 1, FRAME),
            (FRAME - 4, 9, 2, 2 * FRAME),
            (boundary - 2, 5, 2, (boundary - 1) % FRAME + 1 + FRAME),
            (SIZE - 1, 1, 1, (self.chunks[-1][1] - 1) % FRAME + 1),
            (0, SIZE, len(self.chunks), SIZE),
        ]:
            with self.subTest(offset=offset, length=length):
                expected = self.data[offset:offset + length]
                digest = sha256(expected).hexdigest()
                result = self.cli(offset, length, extra=("--range-sha256", digest))
                self.assertEqual(self.out.read_bytes(), expected)
                self.assertEqual(stat.S_IMODE(self.out.stat().st_mode), 0o600)
                self.assertEqual(result, dict(
                    commit=self.pin, path=path(self.oid), oid=self.oid, size=SIZE,
                    offset=offset, length=length, range_sha256=digest,
                    full_oid_verified=length == SIZE,
                    metadata=dict(gets=4, get_bytes=self.meta),
                    packs=dict(gets=gets, get_bytes=fetched),
                    total=dict(gets=4 + gets, get_bytes=self.meta + fetched),
                ))
                rows.append({k: result[k] for k in ("offset", "length", "metadata", "packs", "total")})
                self.out.unlink()
        self.assertEqual(self.pointer.read_bytes(), pointer(self.oid))
        if REPORT:
            print(json.dumps(dict(oid=self.oid, size=SIZE, costs=rows), indent=2))

    def test_explicit_integrity_failures_and_mapping_trust(self):
        self.assertIn(b"regular file", self.cli(pin=self.later, fail=True))
        self.pointer.write_bytes(pointer(self.oid, SIZE + 1))
        self.assertIn(b"size mismatch", self.cli(fail=True))
        self.pointer.write_bytes(pointer(self.oid[:4] + "0" * 60))
        self.assertIn(b"missing", self.cli(fail=True))
        self.pointer.write_bytes(pointer(self.small, 3))
        self.assertIn(b"single-chunk", self.cli(0, 1, pin=self.later, fail=True))
        self.pointer.write_bytes(pointer(self.wrong))
        sample = self.cli(pin=self.later)
        self.assertFalse(sample["full_oid_verified"])
        self.assertEqual(self.out.read_bytes(), self.data[:4096])
        self.out.unlink()
        self.assertIn(b"complete object", self.cli(0, SIZE, pin=self.later, fail=True))
        self.assertIn(b"range SHA-256 mismatch", self.cli(
            pin=self.later, extra=("--range-sha256", "e" * 64), fail=True))

    def test_damage_after_good_frames_leaves_no_output(self):
        _, length, digest, start, _, _ = self.chunks[-1]
        pack = self.store / "packs" / digest[:2] / digest
        with pack.open("r+b", buffering=0) as stream:
            at = start + length - 1
            stream.seek(at)
            saved = stream.read(1)
            try:
                stream.seek(at)
                stream.write(bytes([saved[0] ^ 1]))
                self.assertIn(b"native verification", self.cli(0, SIZE, fail=True))
                result = self.cli()
                self.assertFalse(result["full_oid_verified"])
                self.assertEqual(self.out.read_bytes(), self.data[:4096])
            finally:
                stream.seek(at)
                stream.write(saved)

    def test_malformed_pointer_and_non_regular_input(self):
        clean = pointer(self.oid)
        for bad in [b"", clean[:-1], clean + b"size 123\n", clean.replace(b"\n", b"\r\n"),
                    clean.replace(b"spec/v1", b"spec/v2"), clean.replace(b"sha256", b"sha1"),
                    clean.replace(b"github.com", b"example.invalid"), pointer(self.oid.upper()),
                    pointer("../" + "a" * 61), pointer(self.oid[:-1]), pointer(self.oid, 0),
                    pointer(self.oid, "01"), pointer(self.oid, 1 << 63), clean + b"x" * 1024]:
            self.pointer.write_bytes(bad)
            self.cli(fail=True)
        self.pointer.unlink()
        self.pointer.symlink_to("missing")
        self.cli(fail=True)
        self.pointer.unlink()
        os.mkfifo(self.pointer)
        self.cli(fail=True)

    def test_non_pins_ranges_and_providers(self):
        for pin in ["main", self.pin.upper(), self.pin[:-1], "0" * 64]:
            self.cli(pin=pin, fail=True)
        for start, length in [(0, 0), ("-1", 1), (0, "-1"), (SIZE, 1), (SIZE - 1, 2),
                              ("0x42", 1), ("+2", 2), (0, "2_000"), (0, 1 << 64)]:
            self.cli(start, length, fail=True)
        for store in ["s3://bucket/prefix", "https://example.invalid", self.job / "absent"]:
            self.cli(store=store, fail=True)
        self.assertFalse((self.job / "absent").exists())
        self.cli(extra=("--commit", self.later), fail=True)

    def test_output_collisions_and_absent_parents(self):
        self.cli(output=self.pointer, fail=True)
        self.cli(output=self.job / "-", fail=True)
        self.cli(output=str(self.out) + "/", fail=True)
        self.assertFalse((self.job / "-").exists())
        self.assertFalse(self.out.exists())
        self.assertEqual(self.pointer.read_bytes(), pointer(self.oid))
        reserved = self.store / "refs" / "accidental"
        self.cli(output=reserved, fail=True)
        self.assertFalse(reserved.exists())
        self.cli(output=self.job / "absent" / "data", fail=True)
        self.assertFalse((self.job / "absent").exists())
        self.out.write_bytes(b"keep")
        self.cli(output=self.out, fail=True)
        self.assertEqual(self.out.read_bytes(), b"keep")
        self.out.unlink()
        self.out.symlink_to("dangling")
        self.cli(output=self.out, fail=True)
        self.assertTrue(self.out.is_symlink())
        self.assertFalse((self.job / "dangling").exists())
        self.out.unlink()
        self.out.mkdir()
        self.cli(output=self.out, fail=True)
        self.assertEqual(list(self.out.iterdir()), [])

    def test_plain_local_agent_store_and_short_native_response(self):
        env = dict(self.env, DRIFT_BIN=str(DRIFT), ASTRA_LFS_STORE=str(self.store))
        result = subprocess.run(
            [sys.executable, "-IB", SCRIPT, self.pointer, "--commit", self.pin, "--offset", "7",
             "--length", "11", "-o", self.out], env=env, capture_output=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.out.read_bytes(), self.data[7:18])
        self.out.unlink()
        wrapper = self.job / "truncated-test-drift"
        wrapper.write_text(
            "#!/bin/sh\n"
            'if [ "$4" = cat ]; then printf short; exit 0; fi\n'
            f'exec {shlex.quote(str(DRIFT))} "$@"\n'
        )
        wrapper.chmod(0o700)
        self.assertIn(b"short native range", self.cli(binary=wrapper, fail=True))

    def test_competing_destination_wins_atomic_publish(self):
        wrapper = self.job / "trusted-test-drift"
        wrapper.write_text(
            "#!/bin/sh\n"
            f"if [ \"$4\" = cat ]; then printf winner > {shlex.quote(str(self.out))}; fi\n"
            f"exec {shlex.quote(str(DRIFT))} \"$@\"\n"
        )
        wrapper.chmod(0o700)
        self.cli(output=self.out, binary=wrapper, fail=True)
        self.assertEqual(self.out.read_bytes(), b"winner")


if __name__ == "__main__":
    if REPORT:
        sys.argv.remove("--report")
    unittest.main()
