"""Relaunch the packaged offline worker against disposable folders and a synthetic peer."""

from pathlib import Path
import plistlib
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_offline

OVER_LIMIT = (32 << 20) + 1


class OfflineResume(unittest.TestCase):
    def setUp(self):
        self.mac = test_offline.Offline()
        self.addCleanup(self.mac.doCleanups)
        self.mac.setUp()
        self.lab = self.mac.lab

    def resume(self, phase="ready", **settings):
        settings.setdefault("commit", self.lab.api.head("shots"))
        with self.mac.helper(**settings) as process:
            return self.mac.wait(process, phase)

    def rename(self, old, new):
        self.lab.api.json("apply", {
            "branch": "shots", "base": self.lab.api.head("shots"), "message": "peer rename",
            "ops": [{"op": "rename", "path": old, "to": new}],
        })

    def test_stale_pin_then_resume_local_deletes_and_concurrent_edits(self):
        for name in ("unchanged", "updated"):
            (self.lab.a / name).write_bytes(b"original")
        self.lab.invoke(self.lab.a)
        reviewed = self.resume()
        folder = self.mac.folder
        (folder / "note.txt").write_bytes(b"local")
        (folder / "unchanged").unlink()
        (folder / "updated").unlink()
        (folder / "note.txt~").write_bytes(b"private backup")
        (self.lab.a / "note.txt").write_bytes(b"peer")
        (self.lab.a / "updated").write_bytes(b"peer edit")
        current = self.lab.invoke(self.lab.a)["commit"]

        self.resume("changed", commit=reviewed["commit"])
        self.assertEqual(self.lab.api.head("shots"), current)
        self.assertEqual((folder / "note.txt").read_bytes(), b"local")
        self.assertFalse((folder / "updated").exists())
        self.assertEqual(self.resume()["conflicts"], 1)
        self.lab.invoke(self.lab.b)
        for root in (folder, self.lab.b):
            self.assertEqual((root / "note.txt").read_bytes(), b"peer")
            self.assertEqual([p.read_bytes() for p in root.glob("*conflict*")], [b"local"])
            self.assertFalse((root / "unchanged").exists())
            self.assertEqual((root / "updated").read_bytes(), b"peer edit")
        self.assertEqual((folder / "note.txt~").read_bytes(), b"private backup")
        self.assertNotIn("work/note.txt~", self.lab.paths())

    def test_local_directory_changes_then_remote_removal_of_selected_root(self):
        for name in ("take", "discard"):
            (self.lab.a / name).mkdir()
            (self.lab.a / name / "clip").write_bytes(name.encode())
        self.lab.invoke(self.lab.a)
        self.resume()
        folder = self.mac.folder
        (folder / "take").rename(folder / "final")
        (folder / "discard/clip").unlink()
        (folder / "discard").rmdir()
        before = self.lab.meter()
        self.resume()
        self.assertEqual(self.lab.paths(), {"work", "work/note.txt", "work/final", "work/final/clip"})
        self.assertEqual(self.lab.meter(), before)

        self.lab.api.json("apply", {
            "branch": "shots", "base": self.lab.api.head("shots"), "message": "remove selected root",
            "ops": [{"op": "delete", "path": path} for path in
                    ("work/final/clip", "work/final", "work/note.txt", "work")],
        })
        self.resume("moved")
        self.assertEqual((folder / "final/clip").read_bytes(), b"take")
        self.assertEqual((folder / "note.txt").read_bytes(), b"base")
        self.assertEqual(self.lab.paths(), set())

    def test_moving_into_dot_cache_requires_remote_delete_review_on_resume(self):
        initial = self.resume()
        root = self.mac.folder
        note = root / "note.txt"
        hidden = root / ".cache/note.txt"
        hidden.parent.mkdir()
        note.rename(hidden)
        (root / ".gitignore").write_bytes(b"build/\n")
        (root / "build").mkdir()
        (root / "build/render").write_bytes(b"frame")

        review = self.resume("review", resumeKey=initial["key"])
        self.assertEqual((review["sampleThere"], review["deletesThere"]), (["note.txt"], 1))
        self.assertEqual(self.lab.api.head("shots"), initial["commit"])
        self.assertEqual(hidden.read_bytes(), b"base")

        # Restoring the name cancels the deletion. The visible build output
        # still syncs even though the project lists it in .gitignore.
        hidden.rename(note)
        self.resume(resumeKey=initial["key"])
        self.assertEqual(
            self.lab.paths(), {"work", "work/note.txt", "work/build", "work/build/render"}
        )
        self.lab.invoke(self.lab.b)
        self.assertEqual((self.lab.b / "note.txt").read_bytes(), b"base")
        self.assertEqual((self.lab.b / "build/render").read_bytes(), b"frame")

    def test_peer_moves_while_stopped_preserve_ignored_files_and_selected_root(self):
        cuts = self.lab.a / "cuts"
        cuts.mkdir()
        (cuts / "clip").write_bytes(b"sample")
        self.lab.invoke(self.lab.a)
        self.resume()
        folder = self.mac.folder
        hidden = folder / "cuts/.DS_Store"
        hidden.write_bytes(b"local metadata")
        self.rename("work/cuts", "work/moved")
        self.resume()
        self.assertEqual(hidden.read_bytes(), b"local metadata")
        self.assertFalse((folder / "cuts/clip").exists())
        self.assertEqual((folder / "moved/clip").read_bytes(), b"sample")
        self.assertNotIn("work/cuts", self.lab.paths())
        (folder / "moved/clip").write_bytes(b"unsent")
        self.rename("work", "archive")
        self.resume("moved")
        self.assertEqual((folder / "moved/clip").read_bytes(), b"unsent")
        self.assertEqual(hidden.read_bytes(), b"local metadata")
        self.assertNotIn("work", self.lab.paths())

    def test_same_name_as_deferred_movie_survives_until_limit_increases(self):
        with (self.lab.a / "raw.mov").open("wb") as movie:
            movie.truncate(OVER_LIMIT)
        head = self.lab.invoke(self.lab.a)["commit"]
        self.assertEqual(self.resume()["skipped"], 1)
        movie = self.mac.folder / "raw.mov"
        self.assertFalse(movie.exists())
        movie.write_bytes(b"new local footage")
        before = self.lab.meter()
        self.assertEqual(self.resume()["deferredConflicts"], 1)
        self.assertEqual(self.lab.meter(), before)
        self.assertEqual(self.lab.api.head("shots"), head)
        self.assertEqual(movie.read_bytes(), b"new local footage")
        result = self.resume(fileLimit=256 << 20)
        self.assertEqual((result["conflicts"], result["deferredConflicts"]), (1, 0))
        self.assertEqual(movie.stat().st_size, OVER_LIMIT)
        copy, = movie.parent.glob("*conflict*.mov")
        self.assertEqual(copy.read_bytes(), b"new local footage")
        self.assertIn("work/" + copy.name, self.lab.paths())

    @unittest.skipUnless(sys.platform == "darwin", "local Finder tags")
    def test_peer_rename_of_large_local_upload_keeps_the_only_tagged_copy(self):
        self.resume()
        movie = self.mac.folder / "raw.mov"
        with movie.open("wb") as stream:
            stream.truncate(OVER_LIMIT)
        self.resume()
        key = "com.apple.metadata:_kMDItemUserTags"
        tag = plistlib.dumps(["review\n6"], fmt=plistlib.FMT_BINARY)
        self.lab.put_xattr(movie, key, tag)
        self.assertEqual(self.lab.read_xattr(movie, key), tag)
        self.rename("work/raw.mov", "work/edited.mov")
        before = self.lab.meter()
        result = self.resume()
        self.assertEqual((result["skipped"], result["conflicts"]), (0, 0))
        self.assertEqual(self.lab.meter(), before)
        moved = movie.with_name("edited.mov")
        self.assertEqual(moved.stat().st_size, OVER_LIMIT)
        self.assertEqual(self.lab.read_xattr(moved, key), tag)
        self.assertFalse(movie.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
