"""Recovery at the desktop folder visibility boundaries, using disposable local data."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from reference.driftfs.layout import key
from reference.driftfs.repo import Repo
from reference.driftfs.store import LocalStore
from scripts import astra_folder as folder

BIN = Path(os.environ["DRIFT_BIN"]).resolve(strict=True) if os.getenv("DRIFT_BIN") else None
PATH = "Projects/项目 带空格"
TOOL = "node_modules/依赖/工具.js"
LINK = "node_modules/.bin/执行"
DATA = b"fixture only"

# Exit without finally blocks after writing the payload but before the exclusive rename.
INTERRUPT = """
import json, os, sys
sys.path.insert(0, sys.argv[1])
from reference.driftfs.repo import Repo
from scripts import astra_folder

def stop(event):
    if event["phase"] == "restore" and event["files"] == int(sys.argv[3]):
        os._exit(73)

astra_folder.run(Repo(sys.argv[2]), json.load(sys.stdin), stop)
"""


class FolderRecovery(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.seed = self.root / "seed"
        self.seed.mkdir()
        (self.seed / "keep").write_bytes(b"before")
        self.repo = Repo(self.root / "objects")
        self.base = self.repo.push("main", self.seed).id
        self.source = self.root / "Local 工作区"
        self.dest = self.root / "恢复 copy"
        (self.source / TOOL).parent.mkdir(parents=True)
        (self.source / LINK).parent.mkdir()
        (self.source / ".gitignore").write_bytes(b"node_modules/\n")
        (self.source / TOOL).write_bytes(DATA)
        (self.source / TOOL).chmod(0o751)
        (self.source / TOOL).with_name("空").touch()
        (self.source / LINK).symlink_to("../依赖/工具.js")
        plan = dict(action="plan", path=PATH, source=str(self.source), branch="main")
        self.review = self.call(plan)
        self.assertEqual((self.review["files"], self.review["links"]), (3, 1))
        self.request = dict(plan, action="import", base=self.base, manifest=self.review["manifest"])

    def call(self, request):
        return folder.run(self.repo, request, native=BIN)

    def verify(self, revision, local):
        result = self.call(dict(action="verify", path=PATH, revision=revision, source=str(local)))
        self.assertEqual(result["manifest"], self.review["manifest"])

    def test_lost_import_ack_then_peer_advance_and_source_edit(self):
        cas = LocalStore.cas
        attempts = []

        def lose_reply(store, name, expected, value):
            attempts.append(name)
            cas(store, name, expected, value)
            raise OSError("lost after publication")

        with patch.object(LocalStore, "cas", lose_reply):
            with self.assertRaises(folder.FolderError):
                self.call(self.request)
            pin = self.repo.head("main")[0]
            self.assertEqual(self.repo.snapshot(pin).commit["parents"], [self.base])
            self.verify(pin, self.source)
            with self.assertRaisesRegex(folder.FolderError, "branch changed"):
                self.call(self.request)
        self.assertEqual(attempts, ["refs/main"])

        # Both mutable inputs move on. Restore must still select the verified tree.
        peer = self.repo.push("main", self.seed, base=pin).id
        (self.source / TOOL).write_bytes(b"local edit")
        with self.assertRaises(folder.FolderError):
            self.verify(pin, self.source)
        self.call(dict(action="restore", path=PATH, revision=pin, destination=str(self.dest)))
        self.verify(pin, self.dest)
        self.assertEqual((self.dest / LINK).readlink(), Path("../依赖/工具.js"))
        self.assertEqual((self.dest / LINK).read_bytes(), DATA)
        self.assertEqual((self.dest / TOOL).with_name("空").read_bytes(), b"")
        self.assertEqual((self.source / TOOL).read_bytes(), b"local edit")
        self.assertEqual(self.repo.head("main")[0], peer)

    def test_crashed_restore_retry_rechecks_origin_and_destination(self):
        pin = self.call(self.request)["commit"]
        self.verify(pin, self.source)
        restore = dict(action="restore", path=PATH, revision=pin, destination=str(self.dest))
        child = subprocess.run(
            [sys.executable, "-IB", "-c", INTERRUPT, ROOT, self.root / "objects",
             str(self.review["files"])],
            input=json.dumps(restore).encode(), cwd=self.root, timeout=15, check=False,
        )
        self.assertEqual(child.returncode, 73)
        self.assertFalse(os.path.lexists(self.dest))

        # A prior verification and a complete staging payload cannot mask lost bytes.
        pack = self.repo.snapshot(pin).entry(PATH + "/" + TOOL)["chunks"][0][2]
        location = self.root / "objects" / key("packs", pack)
        data = location.read_bytes()
        location.write_bytes(bytes([data[0] ^ 1]) + data[1:])
        with self.assertRaisesRegex(folder.FolderError, "Integrity"):
            self.call(restore)
        self.assertFalse(os.path.lexists(self.dest))
        location.write_bytes(data)
        self.dest.write_bytes(b"new owner")
        with self.assertRaisesRegex(folder.FolderError, "new destination"):
            self.call(restore)
        self.assertEqual(self.dest.read_bytes(), b"new owner")
        self.dest.rename(self.root / "preserved")
        self.call(restore)
        self.verify(pin, self.dest)
        self.assertEqual(self.repo.head("main")[0], pin)

    @unittest.skipUnless(BIN, "set DRIFT_BIN for the desktop native verifier")
    def test_link_retargeted_after_native_read_prevents_success(self):
        pin = self.call(self.request)["commit"]
        command = folder._native_command

        def edit_after_read(*args, **kwargs):
            result = command(*args, **kwargs)
            link = self.source / LINK
            link.unlink()
            link.symlink_to("../依赖/空")
            return result

        with patch.object(folder, "_native_command", edit_after_read):
            with self.assertRaisesRegex(folder.FolderError, "source changed"):
                self.verify(pin, self.source)
        self.assertEqual((self.source / LINK).read_bytes(), b"")
        self.assertEqual(self.repo.head("main")[0], pin)


if __name__ == "__main__":
    unittest.main(verbosity=2)
