"""Run the linked lighthouse job with a pointer-only clone and three Git LFS objects."""

import hashlib
import json
import os
from pathlib import Path
import platform
import shlex
import shutil
import subprocess
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_lfs_adapter as lfs
import test_worldbuild as world


@unittest.skipUnless(lfs.GIT and lfs.LFS and os.getenv("BLENDER_BIN") and os.getenv("DRIFT_BIN"),
                     "requires Git, Git LFS, BLENDER_BIN and DRIFT_BIN")
class WorldbuildLFS(unittest.TestCase):
    def fetch_selected(self, lab, agent, commit, pin, paths, objects):
        # Only during this serial fetch, add native --stats and record the object paths.
        # Preserve the adapter's original stdin/stdout and the real helper's exit status.
        meter, log = lab.root / "meter", lab.root / "reads"
        meter.write_text(
            "#!/bin/sh\n"
            f"exec 2>>{shlex.quote(str(log))}\n"
            'printf "%s %s %s\\n" "$3" "$4" "${5:-}" >&2\n'
            f'exec {shlex.quote(str(lab.drift))} --stats "$@"\n')
        meter.chmod(0o700)
        with patch.dict(lab.env, DRIFT_BIN=str(meter)):
            lab.git(agent, "lfs", "fetch", "--include=" + ",".join(paths), "origin", commit)
        lines = log.read_text().splitlines()
        commands = [line.split() for line in lines[::2]]
        expected = [["head", "main"]] * len(paths) + [["cat", pin, f"lfs/{objects[p]}"] for p in paths]
        self.assertCountEqual(commands, expected)
        reads = [json.loads(line) for line in lines[1::2]]
        self.assertEqual(len(reads), 2 * len(paths))
        return {k: sum(row[k] for row in reads) for k in ("gets", "get_bytes")} | {
            "commands": {name: sum(cmd[0] == name for cmd in commands) for name in ("head", "cat")}
        }

    def test_offline_agent(self):
        # Reuse the file-only remote, isolated Git config and standalone adapter checks.
        lab = lfs.LocalTransfer()
        self.addCleanup(lab.doCleanups)
        lab.setUp()
        work = lab.root
        artist, agent = work / "artist", work / "agent"
        blender = Path(os.environ["BLENDER_BIN"]).resolve(strict=True)
        env = dict(PATH="/usr/bin:/bin", OMP_NUM_THREADS="1", OPENBLAS_NUM_THREADS="1",
                   VECLIB_MAXIMUM_THREADS="1", PYTHONDONTWRITEBYTECODE="1")
        for name in ("HOME", "TMPDIR", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "BLENDER_USER_RESOURCES",
                     "BLENDER_USER_CONFIG", "BLENDER_USER_SCRIPTS", "BLENDER_USER_DATAFILES",
                     "BLENDER_USER_EXTENSIONS"):
            path = work / ("blender-" + name)
            path.mkdir()
            env[name] = str(path)

        def scene(*args):
            reply = subprocess.run(
                [blender, "-b", "--factory-startup", "--disable-autoexec", "--offline-mode",
                 "-t", "1", "--python-exit-code", "1", "--python",
                 world.ROOT / "examples/worldbuild/scene.py", "--", *args],
                cwd=work, env=env, stdin=subprocess.DEVNULL, timeout=90, capture_output=True)
            self.assertEqual(reply.returncode, 0, (reply.stdout + reply.stderr)[-1800:])

        scene("build", artist)
        (work / "revised.blend").unlink()
        files = world.files(artist)
        self.assertEqual(set(files), {*world.NEEDED, world.UNUSED})
        bodies = {path: (artist / path).read_bytes() for path in files}
        objects = {path: lfs.object_path(data) for path, data in bodies.items()}

        # Measure a direct checkout of exactly these .blend files before adding Git metadata.
        regular = work / "regular"
        cli = (lab.drift, "--store", regular)
        pin = lab.command(work, *cli, "push", artist).strip().decode()
        scene("render", artist, pin, work / "reference")
        scan = json.loads((work / "reference.json").read_text())
        paths = scan["paths"]
        self.assertEqual(paths, world.NEEDED)
        selected = {path: files[path] for path in paths}
        flags = [arg for path in paths for arg in ("--only", path)]
        checkout = work / "selected"
        p = subprocess.run([*cli, "--stats", "checkout", pin, checkout, *flags], cwd=work,
                           env=lab.env, stdin=subprocess.DEVNULL, capture_output=True, timeout=45)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout.strip().decode(), pin)
        self.assertEqual(world.files(checkout), selected)
        direct = json.loads(p.stderr.splitlines()[-1])
        shutil.rmtree(checkout)
        shutil.rmtree(regular)

        lab.git(work, "init", "--quiet", "-b", "main", artist)
        lab.configure(artist)
        lab.git(artist, "remote", "add", "origin", lab.origin)
        (artist / ".gitattributes").write_text("*.blend filter=lfs diff=lfs merge=lfs -text\n")
        lab.git(artist, "add", ".gitattributes", *files)
        lab.git(artist, "commit", "-m", "Publish the linked inlet and offshore library")
        commit = lab.git(artist, "rev-parse", "HEAD").strip().decode()
        lab.publish(artist)
        store = (lab.drift, "--store", lab.store)
        lfs_pin = lab.command(work, *store, "head", "main").strip().decode()
        index = json.loads(lab.command(work, *store, "index", lfs_pin))
        self.assertEqual({k: row["size"] for k, row in index.items() if row["kind"] == "file"},
                         {f"lfs/{objects[k]}": len(v) for k, v in bodies.items()})
        shutil.rmtree(artist)

        lab.git(work, "clone", "--no-local", "-c", "filter.lfs.process=git-lfs filter-process",
                "-c", "filter.lfs.required=true", lab.origin, agent, skip=True)
        lab.configure(agent)
        self.assertEqual(lab.git(agent, "rev-parse", "HEAD").strip().decode(), commit)
        for path, data in bodies.items():
            lab.check_asset(agent, path, data, downloaded=False)

        transfer = self.fetch_selected(lab, agent, commit, lfs_pin, paths, objects)
        for path, data in bodies.items():
            self.assertEqual((agent / path).read_bytes(), lfs.pointer(data))
        self.assertEqual(world.files(agent / ".git/lfs/objects"),
                         {str(objects[path]): files[path] for path in paths})

        # Checkout must now succeed entirely from the agent's three-object cache.
        shutil.rmtree(lab.origin)
        shutil.rmtree(lab.store)
        lab.git(agent, "lfs", "checkout", *paths)
        for path, data in bodies.items():
            lab.check_asset(agent, path, data, downloaded=path in paths)
        self.assertEqual(lab.git(agent, "status", "--porcelain", skip=True), b"")
        shutil.rmtree(agent / ".git")
        (agent / ".gitattributes").unlink()
        (agent / world.UNUSED).unlink()
        self.assertEqual(world.files(agent), selected)
        payload = sum(len(bodies[path]) for path in paths)
        skipped = len(bodies[world.UNUSED])
        for row in (direct, transfer):
            self.assertLessEqual(payload, row["get_bytes"])
            self.assertLess(row["get_bytes"], payload + skipped)
        del bodies, data

        scene("render", agent, commit, work / "offline")
        rgb = (work / "offline.rgb").read_bytes()
        self.assertEqual(len(rgb), 256 * 192 * 3)
        self.assertTrue(rgb == (work / "reference.rgb").read_bytes(), "different offline RGB")
        fields = ("gets", "get_bytes")
        print(json.dumps(dict(
            arch=platform.machine(), macos=platform.mac_ver()[0], blender=scan["blender"],
            git=lab.git(work, "--version").decode().strip(),
            git_lfs=lab.git(work, "lfs", "version").decode().strip(),
            drift=lab.command(work, lab.drift, "--version").decode().strip(),
            binary_sha256=hashlib.sha256(lab.drift.read_bytes()).hexdigest(),
            git_commit=commit, lfs_pin=lfs_pin, direct_pin=pin, paths=paths,
            uploaded_objects=len(objects), fetched_objects=transfer["commands"]["cat"],
            payload_bytes=payload,
            omitted=world.UNUSED, omitted_bytes=skipped,
            direct_checkout={k: direct[k] for k in fields},
            lfs_fetch=transfer,
            matched_pixels=len(rgb) // 3, rgb_sha256=hashlib.sha256(rgb).hexdigest(),
        ), indent=2))


if __name__ == "__main__":
    unittest.main()
