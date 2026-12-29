"""Local Git LFS integration. Set DRIFT_BIN to the native Astra executable."""

import hashlib
import os
from pathlib import Path
import random
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
ADAPTER = ROOT / "scripts/astra-lfs"
SEARCH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
GIT = shutil.which("git", path=SEARCH)
LFS = shutil.which("git-lfs", path=SEARCH)
SHOT = "Scene files/Take 01.bin"
ALT = "Alternate cuts/Spare 02.bin"


def object_path(data):
    oid = hashlib.sha256(data).hexdigest()
    return Path(oid[:2], oid[2:4], oid)


def pointer(data):
    return (f"version https://git-lfs.github.com/spec/v1\n"
            f"oid sha256:{object_path(data).name}\nsize {len(data)}\n").encode()


@unittest.skipUnless(GIT and LFS and os.getenv("DRIFT_BIN"), "requires git, git-lfs and DRIFT_BIN")
class LocalTransfer(unittest.TestCase):
    def setUp(self):
        self.assertTrue(os.access(ADAPTER, os.X_OK), f"missing executable {ADAPTER}")
        self.drift = Path(os.environ["DRIFT_BIN"]).resolve(strict=True)
        workspace = tempfile.TemporaryDirectory(prefix="astra lfs ")
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name).resolve()
        self.store = self.root / "Private Astra store"
        self.origin = self.root / "Bare origin.git"
        home, tools, empty = (self.root / name for name in ("home", "bin", "empty"))
        for path in (self.store, home, tools, empty):
            path.mkdir(mode=0o700)
        (tools / "git-lfs").symlink_to(LFS)
        (tools / "python3").symlink_to(sys.executable)
        # Never inherit a repository, credentials, filters, hooks or a network remote.
        self.env = dict(
            HOME=str(home), XDG_CONFIG_HOME=str(home), TMPDIR=str(self.root),
            PATH=f"{tools}:/usr/bin:/bin", PYTHONNOUSERSITE="1", PYTHONDONTWRITEBYTECODE="1",
            GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_ATTR_NOSYSTEM="1",
            GIT_TEMPLATE_DIR=str(empty), GIT_CEILING_DIRECTORIES=str(self.root.parent),
            GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="core.hooksPath", GIT_CONFIG_VALUE_0=str(empty),
            GIT_ALLOW_PROTOCOL="file", GIT_TERMINAL_PROMPT="0",
            GIT_AUTHOR_NAME="Local A", GIT_AUTHOR_EMAIL="a@example.invalid",
            GIT_COMMITTER_NAME="Local A", GIT_COMMITTER_EMAIL="a@example.invalid",
            ASTRA_LFS_STORE=str(self.store), DRIFT_BIN=str(self.drift),
        )
        self.git(self.root, "init", "--quiet", "--bare", "-b", "main", self.origin)

    def command(self, cwd, *args, skip=False):
        env = self.env | ({"GIT_LFS_SKIP_SMUDGE": "1"} if skip else {})
        result = subprocess.run(args, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                capture_output=True, timeout=45)
        self.assertEqual(result.returncode, 0, (args, result.stderr[-2048:], result.stdout[-512:]))
        return result.stdout

    def git(self, repo, *args, **kwargs):
        return self.command(repo, GIT, *args, **kwargs)

    def configure(self, repo):
        self.git(repo, "lfs", "install", "--local", "--skip-repo")
        for key, value in (
            ("lfs.standalonetransferagent", "astra"),
            ("lfs.customtransfer.astra.path", str(ADAPTER)),
            ("lfs.customtransfer.astra.concurrent", "false"),
        ):
            self.git(repo, "config", "--local", key, value)

    def publish(self, repo):
        self.git(repo, "lfs", "push", "--all", "origin")
        self.git(repo, "push", "origin", "HEAD:refs/heads/main")
        # The built-in standalone file transfer must never populate the bare remote.
        self.assertFalse(any(p.is_file() for p in (self.origin / "lfs/objects").rglob("*")))

    def check_store(self, name, bodies):
        dest = self.root / name
        cmd = (self.drift, "--store", self.store)
        self.command(self.root, *cmd, "verify", "main", "--history")
        self.command(self.root, *cmd, "checkout", "main", dest)
        self.assertFalse(list(self.store.rglob(".git")))
        self.assertFalse(list(dest.rglob(".git")))
        expected = {Path("lfs") / object_path(data): data for data in bodies}
        actual = {}
        for path in dest.rglob("*"):
            self.assertFalse(path.is_symlink())
            if not path.is_dir():
                self.assertTrue(path.is_file())
                actual[path.relative_to(dest)] = path.read_bytes()
        self.assertEqual(actual.keys(), expected.keys())
        for key, data in expected.items():
            self.assertEqual(actual[key], data)

    def check_asset(self, repo, path, data, *, downloaded):
        expected = pointer(data)
        self.assertEqual(self.git(repo, "show", f"HEAD:{path}"), expected)
        cached = repo / ".git/lfs/objects" / object_path(data)
        self.assertEqual(cached.exists(), downloaded, path)
        if downloaded:
            self.assertEqual(cached.read_bytes(), data)
        self.assertEqual((repo / path).read_bytes(), data if downloaded else expected)

    def receive(self, repo, path, data, *merge):
        self.git(repo, "fetch", "origin")
        self.git(repo, "merge", *merge, "origin/main", skip=True)
        self.check_asset(repo, path, data, downloaded=False)
        self.git(repo, "lfs", "fetch", "origin", "HEAD")
        self.assertEqual((repo / path).read_bytes(), pointer(data))
        self.git(repo, "lfs", "checkout")
        self.check_asset(repo, path, data, downloaded=True)

    def test_filtered_clone_and_bidirectional_edits(self):
        a, b = self.root / "First editor", self.root / "Second editor"
        rng = random.Random(831)
        shot, alt, new_shot, new_alt = (rng.randbytes(n) for n in (65539, 32001, 65001, 34111))
        self.git(self.root, "init", "--quiet", "-b", "main", a)
        self.configure(a)
        self.git(a, "remote", "add", "origin", self.origin)
        (a / ".gitattributes").write_text("*.bin filter=lfs diff=lfs merge=lfs -text\n")
        for path, data in ((SHOT, shot), (ALT, alt)):
            (a / path).parent.mkdir()
            (a / path).write_bytes(data)
        self.git(a, "add", ".gitattributes", SHOT, ALT)
        self.git(a, "commit", "-m", "Add two synthetic takes")
        self.publish(a)
        self.check_store("First checkout", (shot, alt))

        # Install the process filter before the clone's first checkout.
        self.git(self.root, "clone", "--no-local", "-c", "filter.lfs.process=git-lfs filter-process",
                 "-c", "filter.lfs.required=true", self.origin, b, skip=True)
        self.configure(b)
        for path, data in ((SHOT, shot), (ALT, alt)):
            self.check_asset(b, path, data, downloaded=False)
        self.git(b, "lfs", "pull", f"--include={SHOT}", "origin")
        self.check_asset(b, SHOT, shot, downloaded=True)
        self.check_asset(b, ALT, alt, downloaded=False)
        self.git(b, "lfs", "pull", "origin")
        self.check_asset(b, ALT, alt, downloaded=True)
        self.git(b, "lfs", "fsck")

        # Both edits start from the same revision. Neither clone can reuse the
        # other's cache when it later fetches the merged content.
        for repo, path, data in ((a, SHOT, new_shot), (b, ALT, new_alt)):
            (repo / path).write_bytes(data)
            self.git(repo, "add", path)
            self.git(repo, "commit", "-m", f"Edit {path}")
        self.publish(a)
        self.receive(b, SHOT, new_shot, "--no-edit")
        self.check_asset(b, ALT, new_alt, downloaded=True)
        self.publish(b)
        self.receive(a, ALT, new_alt, "--ff-only")
        for repo in (a, b):
            self.check_asset(repo, SHOT, new_shot, downloaded=True)
            self.check_asset(repo, ALT, new_alt, downloaded=True)
            self.git(repo, "lfs", "fsck")
            self.assertEqual(self.git(repo, "status", "--porcelain"), b"")
        self.check_store("Final checkout", (shot, alt, new_shot, new_alt))


if __name__ == "__main__":
    unittest.main()
