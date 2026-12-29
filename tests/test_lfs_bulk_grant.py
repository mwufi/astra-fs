"""DRIFT_TEST_MOTO=1 DRIFT_BIN=/path/to/drift python3 -IB tests/test_lfs_bulk_grant.py"""

import json
from pathlib import Path
import random
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_lfs_session as session
from test_lfs_adapter import ALT, SHOT, object_path, pointer

SECOND = "Scene files/Take 02.bin"
MIB = 1 << 20


class BulkGrant(session.GrantSession):
    # Reuse the isolated signer, socket, Git and Moto fixture without rerunning its test.
    test_existing_main_upload_and_selected_pull = None

    def send(self, request):
        name = request.url.removeprefix(f"{session.ENDPOINT}/{session.BUCKET}/{session.PREFIX}/")
        reply = super().send(request)
        if request.method == "GET" and not self.writable:
            self.assertIn(reply.status_code, (200, 206))
            # The SDK's S3Store checks this length against the stream it consumes.
            self.reads.append((name, int(reply.headers["Content-Length"])))
        return reply

    def test_bulk_filtered_pull(self):
        empty = self.root / "empty"
        empty.mkdir()
        repo = session.Repo(self.store, workers=1)
        repo.push("main", empty)
        writer, peer = self.root / "writer", self.root / "peer"
        self.git(self.root, "init", "-q", "--template=", "-b", "main", writer)
        self.git(writer, "remote", "add", "origin", str(self.root / "local-only"))
        self.git(writer, "lfs", "install", "--local", "--skip-repo")
        (writer / ".gitattributes").write_text("*.bin filter=lfs diff=lfs merge=lfs -text\n")
        rng = random.Random(734)
        files = {SHOT: rng.randbytes(9 * MIB + 17), SECOND: rng.randbytes(MIB + 5),
                 ALT: rng.randbytes(3 * MIB + 3)}
        for name, data in files.items():
            (writer / name).parent.mkdir(exist_ok=True)
            (writer / name).write_bytes(data)
        self.git(writer, "add", ".gitattributes", *files)
        self.git(writer, "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid",
                 "commit", "-qm", "Add three takes")
        self.git(writer, "lfs", "fsck")
        self.invoke(writer, "push", "origin", "HEAD")
        tip = repo.snapshot()
        # Use the actual stored metadata lengths for this snapshot.
        self.assertEqual(len(tip.ids), 1)
        metadata = ["refs/main", session.key("commits", tip.id), session.key("pages", tip.ids[0])]
        per_object = [(path, len(self.store.get(path))) for path in metadata]
        packs = {}
        for name, data in files.items():
            chunks = tip.entry("lfs/" + object_path(data).as_posix())["chunks"]
            packs[name] = {session.key("packs", loc[2]) for loc in chunks}
            self.assertTrue(packs[name])
        selected = packs[SHOT] | packs[SECOND]
        self.assertTrue(packs[SHOT].isdisjoint(packs[SECOND]))
        self.assertTrue(selected.isdisjoint(packs[ALT]))
        self.git(self.root, "clone", "--template=", "--no-local",
                 "-c", "filter.lfs.process=git-lfs filter-process",
                 "-c", "filter.lfs.required=true", writer, peer, skip=True)
        cache = peer / ".git/lfs/objects"
        for name, data in files.items():
            self.assertTrue((peer / name).read_bytes() == pointer(data), name)
            self.assertFalse((cache / object_path(data)).exists())

        report = {}
        for run in ("cold", "warm"):
            self.reads = []
            self.invoke(peer, "pull", "--include=Scene files/*.bin,Alternate cuts/*.bin",
                        "--exclude=Alternate cuts/*", "origin")
            self.assertCountEqual(self.calls, [("GET", path) for path, _ in self.reads])
            payload = [(path, n) for path, n in self.reads if path.startswith("packs/")]
            meta = [(path, n) for path, n in self.reads if not path.startswith("packs/")]
            # One initial grant check, then head + commit + page for each cache miss.
            self.assertCountEqual(meta, [("refs/main", 64)] + (2 * per_object if run == "cold" else []))
            self.assertEqual({path for path, _ in payload}, selected if run == "cold" else set())
            for name in (SHOT, SECOND):
                received = sum(n for path, n in payload if path in packs[name])
                self.assertEqual(received, len(files[name]) if run == "cold" else 0, name)
            for name, data in files.items():
                obj = cache / object_path(data)
                if name == ALT:
                    self.assertFalse(obj.exists())
                    self.assertTrue((peer / name).read_bytes() == pointer(data))
                else:
                    self.assertTrue(obj.read_bytes() == data, name)
                    self.assertTrue((peer / name).read_bytes() == data, name)
            pack_bytes = sum(n for _, n in payload)
            meta_bytes = sum(n for _, n in meta)
            report[run] = dict(pack_gets=len(payload), pack_bytes=pack_bytes,
                               metadata_gets=len(meta), metadata_bytes=meta_bytes,
                               total_bytes=pack_bytes + meta_bytes)
        self.git(peer, "fsck", "--full", "--strict")
        self.git(peer, "lfs", "fsck", "--pointers")
        self.git(peer, "-c", f"lfs.fetchexclude={ALT}", "lfs", "fsck", "--objects")
        if __name__ == "__main__":
            print(json.dumps(report, sort_keys=True))


if __name__ == "__main__":
    unittest.main()
