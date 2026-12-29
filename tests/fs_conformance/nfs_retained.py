"""NFSv3 kernel rename, publication, recovery and peer isolation. No mount required."""

import errno
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from backends import Drive
from cases import put
from nfs_links import Client, opaque, service, words

NAME = b".nfs.20051025.cafe"


def entry(parent, name):
    return opaque(parent) + opaque(name)


def retain(client, parent, name=b"doc", expected=(0,)):
    dest = entry(parent, NAME)
    client.call(3, dest, (2,))
    client.call(14, entry(parent, name) + dest, expected)


def links(client, handle):
    reply = client.call(1, opaque(handle))
    reply.read(8)  # fattr3 type and mode
    return reply.uint()


class Retention(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.home = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.url = stack.enter_context(service(self.home, [], os.getenv("DRIFT_BIN")))
        self.drive = Drive(self.home, self.url)
        self.addCleanup(self.drive.close)

    def test_only_mark_a_probed_same_directory_rename(self):
        c = Client(self.drive)
        put(self.drive, "doc", b"user")
        # The exact spelling alone never reserves a name.
        c.call(14, entry(c.root, b"doc") + entry(c.root, NAME))
        self.drive.restart(publish=True)
        c = Client(self.drive)
        self.assertEqual(c.read(c.lookup(c.root, NAME)), b"user")
        c.call(12, entry(c.root, NAME))
        dest = entry(c.root, NAME)
        c.call(3, dest, (2,))
        c.call(8, dest + words(1, 0, 0, 0, 0, 0, 0))
        c.write(c.lookup(c.root, NAME), b"created")
        self.drive.restart(publish=True)
        self.assertEqual(self.drive.read(self.drive.lookup(NAME.decode()), 64, 0), b"created")

    def test_create_consumes_probe_and_other_renames_publish(self):
        c = Client(self.drive)
        self.drive.mkdir("folder")
        folder = c.lookup(c.root, b"folder")
        dest = entry(c.root, NAME)
        c.call(3, dest, (2,))
        c.call(8, dest + words(1, 0, 0, 0, 0, 0, 0))
        c.call(12, dest)
        put(self.drive, "doc", b"ordinary")
        c.call(14, entry(c.root, b"doc") + dest)
        self.assertEqual(self.drive.fs.status()["retained"], 0)
        cross = entry(folder, NAME)
        c.call(3, cross, (2,))
        c.call(14, dest + cross)
        self.assertEqual(self.drive.fs.status()["retained"], 0)
        notes = entry(folder, b".nfs.notes")
        c.call(3, notes, (2,))
        c.call(14, cross + notes)
        self.assertEqual(self.drive.fs.status()["retained"], 0)
        self.drive.restart(publish=True)
        self.assertEqual(self.drive.read(self.drive.lookup("folder/.nfs.notes"), 64, 0), b"ordinary")

    def test_recovery_rename_keeps_late_remove_away_from_reused_name(self):
        c = Client(self.drive)
        put(self.drive, "doc", b"original")
        retain(c, c.root)
        dest = entry(c.root, NAME)
        handle = c.lookup(c.root, NAME)
        self.assertEqual(links(c, handle), 0)
        c.call(14, dest + entry(c.root, b"saved"))
        self.assertEqual(links(c, handle), 1)
        put(self.drive, "doc", b"another")
        retain(c, c.root, expected=(17,))
        c.call(8, dest + words(1, 0, 0, 0, 0, 0, 0))
        c.write(c.lookup(c.root, NAME), b"later")
        c.call(12, dest, (70,))
        self.drive.restart(publish=True)
        for path, body in [("saved", b"original"), ("doc", b"another"), (NAME.decode(), b"later")]:
            self.assertEqual(self.drive.read(self.drive.lookup(path), 64, 0), body)

    def test_claim_between_lookup_and_rename_is_never_overwritten(self):
        put(self.drive, "doc", b"original")
        c = Client(self.drive)
        dest = entry(c.root, NAME)
        c.call(3, dest, (2,))
        put(self.drive, NAME.decode(), b"claimed")
        c.call(14, entry(c.root, b"doc") + dest, (17,))
        self.assertEqual(self.drive.fs.status()["retained"], 0)
        self.drive.restart(publish=True)
        self.assertEqual(self.drive.read(self.drive.lookup("doc"), 64, 0), b"original")
        self.assertEqual(self.drive.read(self.drive.lookup(NAME.decode()), 64, 0), b"claimed")

    def test_keep_durable_edits_local_without_blocking_publication(self):
        put(self.drive, "doc", b"old" * 100000)
        self.drive.restart(publish=True)
        fs = self.drive.fs
        c = Client(self.drive)
        original = c.lookup(c.root, b"doc")
        ino = fs.lookup(1, "doc")
        fs.write(ino, 0, b"a")
        retain(c, c.root)
        self.assertEqual(c.lookup(c.root, NAME), original)
        self.assertEqual(fs.status()["received"], 0)
        fs.write(ino, 1, b"b")
        modified = fs.getattr(ino)["mtime"]
        c.call(2, opaque(original) + words(1, 0o400, 0, 0, 0, 0, 0, 0))
        self.assertEqual(fs.getattr(ino)["mode"], 0o400)
        self.assertEqual(fs.getattr(ino)["mtime"], modified)
        fs.setattr(ino, size=6, mtime=123456)
        fs.fsync(ino)
        self.assertEqual(fs.read(ino, 0, 6), b"abdold")
        self.assertEqual(fs.getattr(ino)["mtime"], 123456)
        put(self.drive, "doc", b"new")
        self.assertTrue(fs.synchronize(force=True))
        self.assertFalse(fs.synchronize(force=True))
        self.assertEqual([r["path"] for r in fs.api.tree("main")["entries"]], ["doc"])
        self.assertEqual(fs.status()["retained"], 1)
        before = fs.pin
        c.call(12, entry(c.root, NAME))
        self.assertEqual(fs.pin, before)
        self.drive.check_queue(0)
        self.assertEqual(fs.status()["retained"], 0)
        c.call(1, opaque(original), (70,))
        self.assertEqual(c.read(c.lookup(c.root, b"doc")), b"new")

    def test_restart_after_process_exit_requires_explicit_recovery(self):
        self.drive.close()
        code = """
import os,sys
sys.path.insert(0,sys.argv[1])
from nfs_retained import Client, Drive, Path, put, retain
d=Drive(Path(sys.argv[2]), sys.argv[3])
put(d, 'doc', b'first')
c=Client(d)
handle=c.lookup(c.root, b'doc')
retain(c,c.root)
c.write(handle, b'later')
os._exit(0)
"""
        subprocess.run([sys.executable, "-IB", "-c", code, HERE, self.home, self.url],
                       check=True, timeout=30)
        self.drive.fs = self.drive.connect()
        fs = self.drive.fs
        self.assertEqual(fs.status()["retained"], 1)
        self.assertFalse(fs.synchronize(force=True))
        self.assertEqual(fs.api.tree("main")["entries"], [])
        self.assertEqual(fs.read(fs.lookup(1, NAME.decode()), 0, 5), b"later")
        c = Client(self.drive)
        self.assertEqual(links(c, c.lookup(c.root, NAME)), 1)
        self.drive.rename(NAME.decode(), "recovered")
        self.drive.restart(publish=True)
        self.assertEqual(self.drive.read(self.drive.lookup("recovered"), 64, 0), b"later")

    def test_peer_claiming_temporary_name_is_never_removed(self):
        put(self.drive, "doc", b"private")
        fs = self.drive.fs
        c = Client(self.drive)
        handle = c.lookup(c.root, b"doc")
        retain(c, c.root)
        fs.api.json("apply", {"base": fs.pin, "branch": "main", "message": "Peer",
                              "ops": [{"op": "mkdir", "path": NAME.decode()}]})
        fs.refresh()
        c.call(12, entry(c.root, NAME), (70,))
        self.assertEqual(c.read(handle), b"private")
        self.assertFalse(fs.synchronize(force=True))
        self.assertEqual(fs.getattr(fs.lookup(1, NAME.decode()))["kind"], "dir")
        self.assertEqual(fs.status()["retained"], 1)
        self.assertEqual(fs.status()["conflicts"], 1)
        self.assertEqual(links(c, handle), 0)
        conflict = next(name for name, _ in fs.readdir(1) if name != NAME.decode())
        c.call(14, entry(c.root, conflict.encode()) + entry(c.root, b"recovered"))
        self.assertEqual(links(c, handle), 1)

    def test_ancestor_rename_does_not_publish_retained_bytes(self):
        self.drive.mkdir("folder")
        put(self.drive, "folder/doc", b"secret")
        c = Client(self.drive)
        folder = c.lookup(c.root, b"folder")
        retain(c, folder)
        self.drive.rename("folder", "moved")
        self.drive.restart()
        fs = self.drive.fs
        self.assertFalse(fs.synchronize(force=True))
        self.assertEqual([e["path"] for e in fs.api.tree("main")["entries"]], ["moved"])
        self.drive.remove("moved/" + NAME.decode())
        self.drive.check_queue(0)

    def test_failed_delete_rolls_back_the_hold(self):
        put(self.drive, "doc", b"saved")
        self.drive.restart(publish=True)
        fs = self.drive.fs
        ino = fs.lookup(1, "doc")
        fs.write(ino, 0, b"later")
        c = Client(self.drive)
        with patch.object(fs, "_apply", side_effect=OSError(errno.EIO, "offline")):
            retain(c, c.root, expected=(5,))
        self.assertEqual(fs.lookup(1, "doc"), ino)
        self.assertEqual(fs.status()["retained"], 0)
        self.drive.restart()
        self.drive.restart(publish=True)
        self.assertEqual(self.drive.read(self.drive.lookup("doc"), 5, 0), b"later")


if __name__ == "__main__":
    unittest.main(verbosity=2)
