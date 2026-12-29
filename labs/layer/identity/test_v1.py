"""Drive the unmodified v1 CLI and the identity model through the same edits."""

import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest

if __package__:
    from .model import Conflict, Root, Volume
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from model import Conflict, Root, Volume

DRIFT = os.getenv("DRIFT_BIN")
STAMP = os.getenv("ASTRA_STAMP_BIN")


@unittest.skipUnless(DRIFT and STAMP, "set DRIFT_BIN and ASTRA_STAMP_BIN")
class RegularFiles(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        (self.root / "empty").mkdir()
        (self.root / "input").write_bytes(b"hello")
        self.fs = Volume(Root("trial"))
        self.tip = self.cli("push", "empty").decode().strip()

    def cli(self, *args, status=0):
        result = subprocess.run([Path(DRIFT).resolve(), "--store", "store", *args],
                                cwd=self.root, env={}, timeout=15, capture_output=True)
        self.assertEqual(result.returncode, status, result.stderr)
        return result.stdout

    def apply(self, *ops, status=0):
        (self.root / "ops").write_text(json.dumps(dict(v=1, ops=ops)))
        result = self.cli("apply", "ops", "--base", self.tip, status=status)
        if not status:
            self.tip = result.decode().strip()

    def patch(self, data, stale=None):
        body = b"PATCH/1\n" + struct.pack("<QQQQQ", 5, 5, 1, 0, 5) + data
        (self.root / "edit").write_bytes(body)
        result = self.cli("patch", "a", "edit", "--base", stale or self.tip, status=3 if stale else 0)
        if not stale:
            reply = json.loads(result)
            self.tip = reply["commit"]
            return reply

    def check(self, expected, path="a"):
        file = dict(self.fs.root.entries)[path]
        raw = subprocess.check_output([Path(STAMP).resolve(), str(file.identity.birth),
                                       str(file.revision), str(self.fs.root.serial)],
                                      cwd=self.root, env={}, timeout=5)
        self.assertEqual(raw.hex(), expected)
        self.assertEqual(self.cli("head", "main").decode().strip(), self.tip)
        self.assertEqual(self.cli("cat", self.tip, path), file.data)
        return json.loads(self.cli("stat", self.tip, path))[path]

    def test_two_creates_in_one_publication_can_share_all_file_fields(self):
        self.apply(*(dict(op="create", path=name, source="input") for name in "ab"))
        for name in "ab":
            self.fs.create(name, b"hello")
        self.assertEqual(self.check("02", "a"), self.check("04", "b"))

    def test_create_rewrite_recreate_and_patch(self):
        create = dict(op="create", path="a", source="input")
        self.apply(create)
        self.fs.create("a", b"hello")
        old = self.fs.open("a")
        row, initial = self.check("02"), self.tip
        self.apply(create, status=1)
        with self.assertRaises(FileExistsError):
            self.fs.create("a", b"hello")
        draft = self.fs.draft(old, b"local")
        self.apply({**create, "op": "replace"})
        self.fs.write(old, b"hello")
        rewritten = self.tip
        self.assertEqual(self.check("0301"), row)
        self.patch(b"local", stale=initial)
        with self.assertRaises(Conflict):
            self.fs.reconnect(draft)

        self.apply(dict(op="delete", path="a"), create)
        self.fs.unlink("a")
        self.fs.create("a", b"hello")
        self.assertEqual(self.check("08"), row)
        self.assertEqual(len({initial, rewritten, self.tip}), 3)
        live = self.fs.open("a")
        self.patch(b"world")
        self.fs.write(live, b"world")
        changed, parent = self.check("0901"), self.tip
        reply = self.patch(b"world")
        self.fs.write(live, b"world")
        self.assertNotEqual(parent, self.tip)
        self.assertEqual(self.check("0902")["chunks"], changed["chunks"])
        self.assertEqual(reply["patch_pack_puts"], 0)
        self.assertEqual(self.cli("cat", initial, "a"), self.fs.read(old))
        self.cli("verify", "main", "--history")

    def test_unrelated_create_stales_v1_base_but_preserves_draft_target(self):
        self.apply(dict(op="put", path="a", source="input"))
        self.fs.create("a", b"hello")
        draft = self.fs.draft(self.fs.open("a"), b"local")
        old_tip = self.tip
        self.apply(dict(op="create", path="b", source="input"))
        self.fs.create("b", b"hello")
        self.patch(b"local", stale=old_tip)
        self.check("02")
        self.fs.reconnect(draft)
        self.assertEqual(self.cli("cat", "main", "a"), b"hello")
        self.assertEqual(dict(self.fs.root.entries)["a"].data, b"local")


if __name__ == "__main__":
    unittest.main()
