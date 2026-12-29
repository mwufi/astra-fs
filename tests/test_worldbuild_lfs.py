"""Compare two pinned lighthouse renders on cold and warm Git LFS workstations."""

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
    def fetch_selected(self, lab, agent, commit, pin, paths, missing):
        # Only during this serial fetch, add native --stats and record the object paths.
        # Preserve the adapter's original stdin/stdout and the real helper's exit status.
        meter, log = lab.root / "meter", lab.root / "reads"
        log.write_text("")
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
        expected = [["head", "main"]] * len(missing)
        expected += [["cat", pin, f"lfs/{lfs.object_path(data)}"] for data in missing.values()]
        self.assertCountEqual(commands, expected)
        reads = [json.loads(line) for line in lines[1::2]]
        self.assertEqual(len(reads), 2 * len(missing))
        return {k: sum(row[k] for row in reads) for k in ("gets", "get_bytes")} | {
            "downloaded": sorted(missing),
            "payload_bytes": sum(map(len, missing.values())),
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

        def scene(*args, incomplete=False):
            reply = subprocess.run(
                [blender, "-b", "--factory-startup", "--disable-autoexec", "--offline-mode",
                 "-t", "1", "--python-exit-code", "1", "--python",
                 world.ROOT / "examples/worldbuild/scene.py", "--", *args],
                cwd=work, env=env, stdin=subprocess.DEVNULL, timeout=90, capture_output=True)
            logs = reply.stdout + reply.stderr
            self.assertEqual(reply.returncode, 1 if incomplete else 0, logs[-1800:])
            if incomplete:
                self.assertIn(b"inlet.blend", logs)
                self.assertIn(b"File format is not supported", logs)

        scene("build", artist)
        files = world.files(artist)
        self.assertEqual(set(files), {*world.NEEDED, world.UNUSED})
        bodies = {path: (artist / path).read_bytes() for path in files}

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

        # Change only the linked library. The shot pointer and headland stay identical.
        (work / "revised.blend").replace(artist / world.BEACON)
        revision = {world.BEACON: (artist / world.BEACON).read_bytes()}
        updated = bodies | revision
        lab.git(artist, "add", world.BEACON)
        lab.git(artist, "commit", "-m", "Raise the lantern and repaint the tower")
        tip = lab.git(artist, "rev-parse", "HEAD").strip().decode()
        changed = lab.git(artist, "diff", "--name-only", commit, tip).decode().splitlines()
        self.assertEqual(changed, [world.BEACON])
        scene("render", artist, tip, work / "revised")
        self.assertEqual(json.loads((work / "revised.json").read_text())["paths"], paths)
        new_oid = lfs.object_path(updated[world.BEACON]).name
        self.assertNotEqual(new_oid, files[world.BEACON])
        lab.git(artist, "lfs", "push", "--object-id", "origin", new_oid)
        lab.git(artist, "push", "origin", "HEAD:refs/heads/main")
        self.assertFalse(any(p.is_file() for p in (lab.origin / "lfs/objects").rglob("*")))
        store = (lab.drift, "--store", lab.store)
        lfs_pin = lab.command(work, *store, "head", "main").strip().decode()
        index = json.loads(lab.command(work, *store, "index", lfs_pin))
        objects = {f"lfs/{lfs.object_path(data)}": len(data)
                   for data in (*bodies.values(), *revision.values())}
        self.assertEqual({k: row["size"] for k, row in index.items() if row["kind"] == "file"}, objects)
        shutil.rmtree(artist)

        def clone(repo, target, expected):
            lab.git(work, "clone", "--no-local", "--no-checkout", lab.origin, repo, skip=True)
            lab.configure(repo)
            lab.git(repo, "checkout", "--detach", target, skip=True)
            self.assertEqual(lab.git(repo, "rev-parse", "HEAD").strip().decode(), target)
            for path, data in expected.items():
                lab.check_asset(repo, path, data, downloaded=False)

        def check_cache(repo, expected):
            self.assertEqual(world.files(repo / ".git/lfs/objects"),
                             {str(lfs.object_path(data)): lfs.object_path(data).name for data in expected})

        initial = {p: bodies[p] for p in paths}
        current = {p: updated[p] for p in paths}
        clone(agent, commit, bodies)
        first = self.fetch_selected(lab, agent, commit, lfs_pin, paths, initial)
        check_cache(agent, initial.values())
        for path, data in bodies.items():
            self.assertEqual((agent / path).read_bytes(), lfs.pointer(data))
        lab.git(agent, "lfs", "checkout", *paths)
        for path, data in bodies.items():
            lab.check_asset(agent, path, data, downloaded=path in paths)

        # With smudging off, changing revisions replaces the old beacon with its new pointer.
        lab.git(agent, "checkout", "--detach", tip, skip=True)
        for path, data in updated.items():
            lab.check_asset(agent, path, data, downloaded=path in paths and path not in changed)
        # Freeze the same warm cache and worktree for a paired filter comparison.
        delta = work / "delta"
        shutil.copytree(agent, delta)
        warm = self.fetch_selected(lab, agent, tip, lfs_pin, paths, revision)
        check_cache(agent, [*initial.values(), *revision.values()])
        check_cache(delta, initial.values())
        changed_warm = self.fetch_selected(lab, delta, tip, lfs_pin, changed, revision)
        self.assertEqual(changed_warm, warm)
        check_cache(delta, [*initial.values(), *revision.values()])

        # A successful changed-only fetch and checkout can leave a cold worker unrenderable.
        narrow = work / "narrow"
        clone(narrow, tip, updated)
        partial = self.fetch_selected(lab, narrow, tip, lfs_pin, changed, revision)
        check_cache(narrow, revision.values())
        lab.git(narrow, "lfs", "checkout", *paths)
        for path, data in updated.items():
            lab.check_asset(narrow, path, data, downloaded=path in changed)
        self.assertEqual(partial, warm)
        scene("render", narrow, tip, work / "incomplete", incomplete=True)
        self.assertFalse((work / "incomplete.rgb").exists())
        shutil.rmtree(narrow)

        fresh = work / "fresh"
        clone(fresh, tip, updated)
        cold = self.fetch_selected(lab, fresh, tip, lfs_pin, paths, current)
        check_cache(fresh, current.values())
        self.assertLess(warm["gets"], cold["gets"])
        self.assertLess(warm["get_bytes"], cold["get_bytes"])
        shutil.rmtree(lab.origin)
        shutil.rmtree(lab.store)

        # Export both cold and warm selections without any remote, then recover the prior
        # pin from the warm cache. Only the three reviewed files reach each renderer.
        def export(repo, name, expected):
            lab.git(repo, "lfs", "checkout", *paths)
            for path, data in expected.items():
                lab.check_asset(repo, path, data, downloaded=path in paths)
            self.assertEqual(lab.git(repo, "status", "--porcelain", skip=True), b"")
            for path in paths:
                target = work / name / path
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(repo / path, target)

        export(agent, "warm", updated)
        export(delta, "changed-only", updated)
        export(fresh, "cold", updated)
        lab.git(agent, "checkout", "--detach", commit, skip=True)
        export(agent, "original", bodies)
        for repo in (agent, delta, fresh):
            shutil.rmtree(repo)
        skipped = len(bodies[world.UNUSED])
        for row in (direct, first):
            self.assertLessEqual(first["payload_bytes"], row["get_bytes"])
            self.assertLess(row["get_bytes"], first["payload_bytes"] + skipped)
        del bodies, updated, data

        def pixels(name, target, reference):
            scene("render", work / name, target, work / (name + "-render"))
            rgb = (work / (name + "-render.rgb")).read_bytes()
            self.assertEqual(len(rgb), 256 * 192 * 3)
            self.assertTrue(rgb == (work / (reference + ".rgb")).read_bytes(), f"{name} RGB mismatch")
            return rgb

        before = pixels("original", commit, "reference")
        after = pixels("warm", tip, "revised")
        self.assertTrue(after == pixels("cold", tip, "revised"))
        self.assertTrue(after == pixels("changed-only", tip, "revised"))
        changed_pixels = sum(before[i:i + 3] != after[i:i + 3] for i in range(0, len(after), 3))
        self.assertGreater(changed_pixels, 500)
        print(json.dumps(dict(
            arch=platform.machine(), macos=platform.mac_ver()[0], blender=scan["blender"],
            git=lab.git(work, "--version").decode().strip(),
            git_lfs=lab.git(work, "lfs", "version").decode().strip(),
            drift=lab.command(work, lab.drift, "--version").decode().strip(),
            binary_sha256=hashlib.sha256(lab.drift.read_bytes()).hexdigest(),
            git_commit=commit, revised_commit=tip, lfs_pin=lfs_pin, direct_pin=pin, paths=paths,
            uploaded_objects=len(objects), omitted=world.UNUSED, omitted_bytes=skipped,
            beacon_oid=dict(original=files[world.BEACON], revised=new_oid),
            direct_checkout={k: direct[k] for k in ("gets", "get_bytes")},
            first_fetch=first, revised_warm=warm, revised_cold=cold, changed_only_warm=changed_warm,
            changed_only_cold=dict(partial, render_failed=True, missing=sorted(set(paths) - set(changed))),
            matched_renders=["original", "revised_warm", "changed_only_warm", "revised_cold"],
            matched_pixels_per_render=len(after) // 3, changed_pixels=changed_pixels,
            original_rgb_sha256=hashlib.sha256(before).hexdigest(),
            revised_rgb_sha256=hashlib.sha256(after).hexdigest(),
        ), indent=2))


if __name__ == "__main__":
    unittest.main()
