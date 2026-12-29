"""Black-box tests of the native, optimistic multi-file transaction."""

import concurrent.futures
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE / "reference"))
from driftfs.repo import Repo

BINARY = Path(os.environ.get("DRIFT_BIN", HERE / "drift")).resolve(strict=True)


class ApplyTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.store = self.root / "store"
        self.env = dict(os.environ, DRIFT_STORE=str(self.store))
        self.env.pop("DRIFT_CACHE", None)
        src = self.root / "src"
        (src / "old").mkdir(parents=True)
        (src / "old/code").write_bytes(b"v1")
        (src / "old/code").chmod(0o751)
        (src / "old-note").write_bytes(b"unrelated")
        (src / "archive").mkdir()
        (src / "archive/obsolete").touch()
        self.base = self.cli("push", src).strip().decode()
        self.repo = Repo(self.store)
        self.bundle = self.root / "bundle"
        (self.bundle / "files").mkdir(parents=True)
        self.payload = bytes(range(256)) * 1025
        (self.bundle / "files/input").write_bytes(self.payload)
        self.manifest = self.bundle / "ops.json"

    def cli(self, *args, expect=0):
        result = subprocess.run(
            [BINARY, *args],
            env=self.env,
            cwd=self.root,
            check=False,
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, expect, (args, result.stderr))
        return result.stdout

    def apply(self, ops, *args, base=None, expect=0):
        self.manifest.write_text(json.dumps({"v": 1, "ops": ops}))
        return (
            self.cli("apply", self.manifest, "--base", base or self.base, *args, expect=expect)
            .decode()
            .strip()
        )

    def objects(self, kind):
        return {p.name for p in (self.store / kind).glob("*/*")}

    def test_ordered_edits_single_publication_and_merge(self):
        self.cli("fork", "main", "worker")
        packs = self.objects("packs")
        worker = self.apply(
            [
                {"op": "replace", "path": "old/code", "source": "files/input"},
                {"op": "create", "path": "old/new", "source": "files/input", "mode": 384},
                {"op": "mkdir", "path": "tmp", "mode": 448},
                {"op": "rename", "path": "old", "to": "tmp/sub"},
                {"op": "rename", "path": "tmp", "to": "子"},
                {"op": "delete", "path": "archive/obsolete"},
                {"op": "delete", "path": "archive"},
                {"op": "symlink", "path": "shortcut", "target": "子/sub/new"},
                {"op": "put", "path": "--odd\nname", "source": "files/input"},
                {"op": "chmod", "path": "--odd\nname", "mode": 0},
            ],
            "-b",
            "worker",
            "-m",
            "batch ✓",
        )
        self.assertEqual(self.objects("commits"), {self.base, worker})
        self.assertEqual(len(self.objects("packs") - packs), 1)
        self.assertEqual(self.cli("head", "main").decode().strip(), self.base)
        self.assertEqual(self.cli("cat", "main", "old/code"), b"v1")
        snap = self.repo.snapshot("worker")
        self.assertEqual(snap.id, worker)
        self.assertEqual(snap.commit["parents"], [self.base])
        self.assertEqual(snap.commit["message"], "batch ✓")
        self.assertEqual(snap.read("子/sub/code"), self.payload)
        self.assertEqual(snap.read("子/sub/new"), self.payload)
        self.assertEqual(snap.read("--odd\nname"), self.payload)
        self.assertEqual(snap.entry("子")["mode"], 0o700)
        self.assertEqual(snap.entry("子/sub/code")["mode"], 0o751)
        self.assertEqual(snap.entry("子/sub/new")["mode"], 0o600)
        self.assertEqual(snap.entry("--odd\nname")["mode"], 0)
        self.assertEqual(snap.entry("shortcut")["target"], "子/sub/new")
        self.assertEqual(snap.read("old-note"), b"unrelated")
        for removed in ("archive", "archive/obsolete", "tmp", "old", "old/code"):
            self.assertNotIn(removed, snap.entries)
        snap.verify()
        self.cli("verify", worker)
        main = self.apply([{"op": "put", "path": "old-note", "source": "files/input"}])
        merged = self.cli("merge", worker, "--base", main).decode().strip()
        self.assertEqual(self.cli("cat", merged, "old-note"), self.payload)
        self.assertEqual(self.cli("cat", merged, "子/sub/new"), self.payload)
        self.cli("verify", merged)

    def test_metadata_only_and_unchanged_bytes_reuse_locators(self):
        before = self.repo.snapshot().entry("old/code")
        packs = self.objects("packs")
        (self.bundle / "same").write_bytes(b"v1")
        first = self.apply([{"op": "put", "path": "old/code", "source": "same"}])
        self.assertEqual(self.repo.snapshot().entry("old/code")["mode"], 0o751)
        self.apply(
            [
                {"op": "rename", "path": "old/code", "to": "new"},
                {"op": "chmod", "path": "new", "mode": 0o644},
            ],
            base=first,
        )
        now = self.repo.snapshot().entry("new")
        self.assertEqual(now["chunks"], before["chunks"])
        self.assertEqual(now["mode"], 0o644)
        self.assertEqual(self.objects("packs"), packs)

    def test_invalid_late_edit_rolls_back_without_new_objects(self):
        before = {kind: self.objects(kind) for kind in ("packs", "pages", "commits")}
        for op in [
            {"op": "delete", "path": "old"},
            {"op": "delete", "path": "missing"},
            {"op": "create", "path": "old/code", "source": "files/input"},
            {"op": "put", "path": "old", "source": "files/input"},
            {"op": "put", "path": "new/child", "source": "files/input"},
            {"op": "replace", "path": "absent", "source": "files/input"},
            {"op": "replace", "path": "new", "source": "missing"},
            {"op": "mkdir", "path": "absent/dir"},
            {"op": "rename", "path": "old", "to": "old/sub"},
            {"op": "rename", "path": "old", "to": "archive"},
            {"op": "rename", "path": "old", "to": "absent/sub"},
            {"op": "rename", "path": "old", "to": "old"},
            {"op": "rename", "path": "new", "to": "../escape"},
            {"op": "symlink", "path": "link", "target": "../escape"},
            {"op": "symlink", "path": "link", "target": "/absolute"},
            {"op": "chmod", "path": "missing", "mode": 0o755},
            {"op": "chmod", "path": "new", "mode": 512},
            {"op": "chmod", "path": "new", "mode": -1},
            {"op": "chmod", "path": "new", "mode": "0755"},
            {"op": "chmod", "path": "new"},
            {"op": "mkdir", "path": "a", "unexpected": 0},
            {"op": "unknown", "path": "a"},
        ]:
            with self.subTest(op=op):
                self.apply([{"op": "put", "path": "new", "source": "files/input"}, op], expect=1)
        self.assertEqual(self.cli("head", "main").decode().strip(), self.base)
        self.assertEqual({kind: self.objects(kind) for kind in before}, before)

    def test_no_unsafe_source_or_target(self):
        (self.bundle / "link").symlink_to("files/input")
        (self.bundle / "linked").symlink_to(self.root / "src", target_is_directory=True)
        os.link(self.root / "src/old/code", self.bundle / "hardlink")
        os.mkfifo(self.bundle / "fifo")
        for key in ("source", "path"):
            values = ["", "/tmp/x", ".", "..", "x/../y", "x//y", "x/", "./x", "x\0y"]
            if key == "source":
                values += [
                    "link",
                    "linked/old-note",
                    "hardlink",
                    "fifo",
                    "files",
                    "../src/old-note",
                ]
            for value in values:
                with self.subTest(key=key, value=value):
                    op = {"op": "put", "path": "new", "source": "files/input"}
                    op[key] = value
                    self.apply([op], expect=1)
        self.apply(
            [
                {"op": "symlink", "path": "link", "target": "old"},
                {"op": "create", "path": "link/input", "source": "files/input"},
            ],
            expect=1,
        )
        self.assertEqual(self.cli("head", "main").decode().strip(), self.base)

    def test_linux_limits_use_bytes_and_include_renamed_descendants(self):
        valid = "é" * 127 + "x"
        oversized = "é" * 128
        target = "/".join([valid] * 16)
        self.assertEqual((len(valid.encode()), len(target.encode())), (255, 4095))
        # A later deletion must not hide an invalid intermediate operation.
        for op in [
            {"op": "mkdir", "path": oversized},
            {"op": "symlink", "path": "link", "target": target + "/é"},
        ]:
            self.apply([op, {"op": "delete", "path": op["path"]}], expect=1)
        parents = [{"op": "mkdir", "path": "/".join([valid] * n)} for n in range(1, 16)]
        dest = parents[-1]["path"] + "/" + "z" * 252
        self.assertLessEqual(len(dest.encode()), 4095)
        self.assertGreater(len((dest + "/code").encode()), 4095)
        move = {"op": "rename", "path": "old", "to": dest}
        self.apply([*parents, move], expect=1)
        self.apply([*parents, move, {"op": "rename", "path": dest, "to": "old"}], expect=1)
        self.assertEqual(self.cli("head", "main").decode().strip(), self.base)
        tip = self.apply(
            [
                {"op": "create", "path": valid, "source": "files/input"},
                {"op": "symlink", "path": "link", "target": target},
            ]
        )
        out = self.root / "restored"
        self.cli("verify", tip)
        self.cli("checkout", tip, out)
        self.assertEqual((out / valid).read_bytes(), self.payload)
        self.assertEqual(os.readlink(out / "link"), target)

    def test_checkout_anchors_paths_that_exceed_a_single_syscall(self):
        # A multi-byte name straddles the kernel path limit in the destination.
        part = "é" * 127 + "x"
        dirs = ["/".join([part] * i) for i in range(1, 16)]
        filename = dirs[-1] + "/" + part
        link = dirs[-1] + "/" + "b" * 255
        directory = dirs[-1] + "/" + "c" * 255
        self.assertEqual(len(filename.encode()), 4095)
        ops = [{"op": "mkdir", "path": path} for path in dirs]
        ops.extend(
            [
                {"op": "create", "path": filename, "source": "files/input", "mode": 0o751},
                {"op": "symlink", "path": link, "target": part},
                {"op": "mkdir", "path": directory, "mode": 0o710},
            ]
        )
        self.cli("fork", self.base, "review")
        tip = self.apply(ops, "-b", "review")
        self.cli("promote", tip, "--base", self.base)
        self.cli("verify", tip, "--history")
        for tag, extra in [("all", []), ("some", ["--only", dirs[-1]])]:
            dest = self.root / tag
            self.cli("checkout", tip, dest, *extra)
            parent = dest / dirs[-1]
            fd = os.open(parent, os.O_DIRECTORY)
            try:
                self.assertEqual(os.readlink("b" * 255, dir_fd=fd), part)
                self.assertEqual(os.stat(part, dir_fd=fd).st_mode & 0o777, 0o751)
                self.assertEqual(os.stat("c" * 255, dir_fd=fd).st_mode & 0o777, 0o710)
                with os.fdopen(os.open(part, os.O_RDONLY, dir_fd=fd), "rb") as data:
                    self.assertEqual(data.read(), self.payload)
            finally:
                os.close(fd)
        loc = json.loads(self.cli("stat", tip, filename))[filename]["chunks"][0]
        (self.store / "packs" / loc[2][:2] / loc[2]).write_bytes(b"bad")
        dest = self.root / "broken"
        self.cli("checkout", tip, dest, "--only", filename, expect=1)
        self.assertFalse(dest.exists(), "a corrupt long file left a partial tree")

    def test_bundle_sources_open_one_component_at_a_time(self):
        # The relative name fits v1, but adding the bundle prefix exceeds PATH_MAX.
        part = "p" * 63
        parents = [part] * 63
        source = "/".join([*parents, part])
        self.assertEqual(len(source), 4095)
        (self.bundle / "payload").write_bytes(self.payload)
        with ExitStack() as stack:
            fd = os.open(self.bundle, os.O_RDONLY | os.O_DIRECTORY)
            stack.callback(os.close, fd)
            for name in parents:
                os.mkdir(name, dir_fd=fd)
                fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY, dir_fd=fd)
                stack.callback(os.close, fd)
            os.rename(self.bundle / "files", "extra", dst_dir_fd=fd)
            os.rename(self.bundle / "payload", part, dst_dir_fd=fd)

        # Both inputs exist. Only the second is within the 64 component limit.
        too_deep = "/".join([*parents, "extra", "input"])
        self.apply([{"op": "create", "path": "new", "source": too_deep}], expect=1)
        tip = self.apply([{"op": "create", "path": "new", "source": source}])
        self.assertEqual(self.cli("cat", tip, "new"), self.payload)

    def test_manifest_at_byte_limit_and_unsafe_bundle_inputs(self):
        ops = [
            {"op": "create", "path": "old/new", "source": "files/input"},
            {"op": "symlink", "path": "archive/current", "target": "../old/new"},
        ]
        self.manifest.write_bytes(json.dumps({"v": 1, "ops": ops}).encode().ljust(1 << 20))
        alias = self.root / "alias"
        alias.symlink_to(self.bundle, target_is_directory=True)
        self.cli("apply", alias / "ops.json", "--base", self.base, expect=1)
        fifo = self.bundle / "fifo"
        os.mkfifo(fifo)
        self.cli("apply", fifo, "--base", self.base, expect=1)
        tip = self.cli("apply", self.manifest, "--base", self.base).decode().strip()
        dest = self.root / "out"
        self.cli("checkout", tip, dest)
        self.assertEqual(os.readlink(dest / "archive/current"), "../old/new")
        self.assertEqual((dest / "archive/current").read_bytes(), self.payload)

    def test_bad_schema_and_unsafe_manifest(self):
        for data in [
            b"{}",
            b'{"v":1,"ops":[]}',
            b'{"v":1,"ops":[null]}',
            b'{"v":2,"ops":[{"op":"mkdir","path":"a"}]}',
            b'{"v":1,"ops":[{"op":"mkdir","path":"a","path":"b"}]}',
            b'{"v":1,"ops":[{"op":"delete","path":"old-note","recursive":true}]}',
            b'{"v":1,"ops":[{"op":"mkdir","path":"a"}],"extra":true}',
            b'{"v":1,"ops":[{"op":"mkdir","path":"a"}]}' + b" " * (1 << 20),
            json.dumps({"v": 1, "ops": [{"op": "mkdir", "path": "x"}] * 4097}).encode(),
            b'{"v":1,"ops":[{"op":"mkdir","path":"\xff"}]}',
        ]:
            with self.subTest(length=len(data), sample=data[:80]):
                self.manifest.write_bytes(data)
                self.cli("apply", self.manifest, "--base", self.base, expect=1)
        self.manifest.write_text('{"v":1,"ops":[{"op":"mkdir","path":"new"}]}')
        link = self.bundle / "link.json"
        link.symlink_to(self.manifest)
        self.cli("apply", link, "--base", self.base, expect=1)
        self.cli("apply", self.manifest, expect=1)
        self.cli("apply", self.manifest, "--base", self.base, "--only", "old", expect=1)
        self.assertEqual(self.cli("head", "main").decode().strip(), self.base)

    def test_racing_batches_never_mix(self):
        def publish(i):
            folder = self.root / f"worker-{i}"
            folder.mkdir()
            (folder / "input").write_text(str(i))
            manifest = folder / "ops.json"
            manifest.write_text(
                json.dumps(
                    {
                        "v": 1,
                        "ops": [
                            {"op": "replace", "path": "old/code", "source": "input"},
                            {"op": "create", "path": "winner", "source": "input"},
                        ],
                    }
                )
            )
            return subprocess.run(
                [BINARY, "apply", manifest.name, "--base", self.base],
                cwd=folder,
                env=self.env,
                check=False,
                capture_output=True,
                timeout=30,
            )

        with concurrent.futures.ThreadPoolExecutor(8) as pool:
            results = list(pool.map(publish, range(8)))
        codes = [p.returncode for p in results]
        self.assertEqual(sorted(codes), [0] + [3] * 7, [p.stderr for p in results])
        i = codes.index(0)
        self.assertEqual(self.cli("head", "main"), results[i].stdout)
        self.assertEqual(self.cli("cat", "main", "old/code"), str(i).encode())
        self.assertEqual(self.cli("cat", "main", "winner"), str(i).encode())
        self.assertEqual(self.cli("cat", self.base, "old/code"), b"v1")
        self.apply([{"op": "delete", "path": "winner"}], expect=3)
        self.assertEqual(self.cli("head", "main"), results[i].stdout)
        self.cli("verify", "main")


if __name__ == "__main__":
    unittest.main(verbosity=2)
