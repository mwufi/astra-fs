"""Exercise scripts/astra-lfs on local pipes with DRIFT_BIN. No Git or network."""

import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest


ADAPTER = Path(__file__).resolve().parents[1] / "scripts/astra-lfs"
DRIFT = os.getenv("DRIFT_BIN")
PRIVATE = b"private-fixture-marker"
BLOCK = 1 << 20


def line(request):
    return json.dumps(request).encode() + b"\n"


def digest(data):
    return hashlib.sha256(data).hexdigest()


def done(oid):
    return dict(event="complete", oid=oid)


def rejected(oid):
    return dict(**done(oid), error=dict(code=1, message="Astra could not verify or transfer this LFS object."))


def progress(oid, total, delta):
    return dict(event="progress", oid=oid, bytesSoFar=total, bytesSinceLast=delta)


@unittest.skipUnless(DRIFT, "set DRIFT_BIN to native Astra 0.7.1 or later")
class Protocol(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.store, self.tmp = self.root / "store", self.root / "downloads"
        self.tmp.mkdir()
        self.source = self.root / "private-fixture-marker source"
        self.env = dict(PATH=os.defpath, HOME=str(self.root), TMPDIR=str(self.tmp),
                        ASTRA_LFS_STORE=str(self.store), DRIFT_BIN=str(Path(DRIFT).resolve(strict=True)))
        seed = self.root / "seed"
        seed.mkdir()
        (seed / "keep").write_bytes(PRIVATE)
        self.base = self.native("push", seed).strip()

    def native(self, *args):
        return subprocess.check_output([self.env["DRIFT_BIN"], "--store", self.store, *args],
                                       cwd=self.root, env=self.env, stdin=subprocess.DEVNULL,
                                       stderr=subprocess.PIPE, timeout=20)

    def head(self):
        return self.native("head", "main").strip()

    def exchange(self, raw, status=0):
        result = subprocess.run([sys.executable, "-IB", ADAPTER], cwd=self.root, input=raw,
                                env=self.env, capture_output=True, timeout=20)
        self.assertFalse(result.stderr, "adapter emitted private diagnostics")
        self.assertFalse(PRIVATE in result.stdout or os.fsencode(self.store) in result.stdout)
        self.assertEqual(result.returncode, status)
        events = [json.loads(row) for row in result.stdout.splitlines()]
        for event in events:
            if "error" in event:
                self.assertFalse(str(self.root) in json.dumps(event), "failure exposed a path")
        return events

    def transfer(self, op, *requests):
        raw = line(dict(event="init", operation=op))
        raw += b"".join(line(dict(event=op, **req)) for req in requests)
        reply = self.exchange(raw + line(dict(event="terminate")))
        self.assertEqual(reply[0], {})
        self.assertEqual({str(p) for p in self.tmp.iterdir()},
                         {row["path"] for row in reply if "path" in row})
        return reply[1:]

    def upload(self, data):
        self.source.write_bytes(data)
        oid, size = digest(data), len(data)
        request = dict(oid=oid, size=size, path=str(self.source))
        self.assertEqual(self.transfer("upload", request), [progress(oid, size, size), done(oid)])
        return request

    def check_file(self, event, data):
        path = Path(event["path"])
        self.assertEqual(event, dict(**done(digest(data)), path=str(path)))
        self.assertEqual(path.parent, self.tmp)
        info = path.lstat()
        self.assertTrue(stat.S_ISREG(info.st_mode))
        self.assertEqual(stat.S_IMODE(info.st_mode), 0o600)
        self.assertTrue(path.read_bytes() == data)
        path.unlink()  # Git LFS owns a successful handoff.

    def test_rejected_uploads_preserve_head_and_hide_details(self):
        self.source.write_bytes(PRIVATE)
        link = self.root / "link"
        link.symlink_to(self.source)
        oid = digest(PRIVATE)
        request = dict(oid=oid, size=len(PRIVATE), path=str(self.source))
        invalid = [request | {"path": str(self.root / "missing")}, request | {"path": str(link)},
                   request | {"path": self.source.name}, request | {"oid": digest(b"other")},
                   request | {"action": {"href": PRIVATE.decode()}},
                   *(request | {"size": n} for n in (0, len(PRIVATE) + 1, -1, True, "1", 2**63))]
        self.assertEqual(self.transfer("upload", *invalid), [rejected(r["oid"]) for r in invalid])
        self.assertEqual(self.head(), self.base)
        self.assertEqual(self.native("cat", "main", "keep"), PRIVATE)

    def test_empty_and_duplicate_are_idempotent(self):
        request = self.upload(b"")
        oid, pin = request["oid"], self.head()
        self.assertNotEqual(pin, self.base)
        self.assertEqual(self.transfer("upload", request), [progress(oid, 0, 0), done(oid)])
        events = self.transfer("download", dict(oid=oid, size=0))
        self.assertEqual(events[:-1], [progress(oid, 0, 0)])
        self.check_file(events[-1], b"")
        self.assertEqual(self.head(), pin)

    def test_nonfatal_failure_then_success_and_exact_progress(self):
        data = hashlib.shake_256(PRIVATE).digest(2 * BLOCK + 17)
        oid, n = digest(data), len(data)
        self.source.write_bytes(data)
        good = dict(oid=oid, size=n, path=str(self.source))
        self.assertEqual(self.transfer("upload", good | {"size": n - 1}, good),
                         [rejected(oid), progress(oid, n, n), done(oid)])
        pin = self.head()
        missing = digest(b"missing")
        events = self.transfer("download", dict(oid=missing, size=7), dict(oid=oid, size=n))
        self.assertEqual(events[:-1], [rejected(missing), progress(oid, BLOCK, BLOCK),
                                       progress(oid, 2 * BLOCK, BLOCK), progress(oid, n, 17)])
        self.check_file(events[-1], data)
        self.assertEqual(self.head(), pin)

    def test_wrong_download_lengths_and_corrupt_pack_leave_no_files(self):
        request = self.upload(PRIVATE)
        oid, n, pin = request["oid"], len(PRIVATE), self.head()
        self.assertEqual(self.transfer("download", dict(oid=oid, size=n - 1),
                                       dict(oid=oid, size=n + 1)),
                         [rejected(oid), progress(oid, n, n), rejected(oid)])
        self.assertEqual(self.head(), pin)
        # Damage the last chunk after a verified prefix has reached the temp file.
        request = self.upload(hashlib.shake_256(b"driftfs chunk test v1").digest(2 * BLOCK + 17))
        oid, n, pin = request["oid"], request["size"], self.head()
        name = f"lfs/{oid[:2]}/{oid[2:4]}/{oid}"
        chunks = json.loads(self.native("stat", pin, name))[name]["chunks"]
        self.assertGreater(len(chunks), 1)
        _, length, pack, offset, _, _ = chunks[-1]
        with (self.store / "packs" / pack[:2] / pack).open("r+b") as stream:
            stream.seek(offset)
            changed = stream.read(1)[0] ^ 1
            stream.seek(offset)
            stream.write(bytes([changed]))
        events = self.transfer("download", dict(oid=oid, size=n))
        self.assertEqual(events[-1], rejected(oid))
        self.assertEqual(events[-2]["bytesSoFar"], n - length)
        self.assertEqual(self.transfer("upload", request), [rejected(oid)])
        self.assertEqual(self.head(), pin)

    def test_bounded_headers_duplicate_keys_and_malformed_oid_stop_the_session(self):
        init = line(dict(event="init", operation="upload"))
        boundary = init[:-1].ljust(65535) + b"\n"
        self.assertEqual(self.exchange(boundary), [{}])
        failure, = self.exchange(b" " + boundary, status=1)
        self.assertEqual(failure["error"]["code"], 1)
        self.source.write_bytes(PRIVATE)
        valid = line(dict(event="upload", oid=digest(PRIVATE), size=len(PRIVATE), path=str(self.source)))
        duplicate = b'{"event":"upload",' + valid[1:]
        for bad in [b" " + valid[:-1].ljust(65535) + b"\n", duplicate,
                    *(line(dict(event="upload", oid=x)) for x in
                      (PRIVATE.decode(), "0" * 63, "a" * 65, "A" * 64, "0" * 63 + "/", None))]:
            self.assertEqual(self.exchange(init + bad + valid, status=1), [{}, rejected("")])
        self.assertEqual(self.head(), self.base)
        self.assertEqual(list(self.tmp.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
