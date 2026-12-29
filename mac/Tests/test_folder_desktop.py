"""Exercise the app's actual Swift folder client with disposable Python helpers.

Use DRIFT_TEST_MOTO=1 in a Moto/boto3 environment to cover the R2 stdin path.
"""

from __future__ import annotations

import contextlib
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from folder_benchmark import repository
from test_astra_folder import CLI, PACKAGE, TOOL, node_fixture

from reference.driftfs.repo import Repo

SWIFT = ROOT / "mac/App"
MALFORMED = """
import json, sys
request = json.loads(sys.stdin.readline())
print(json.dumps({"result": {"action": request["action"], "path": request["path"],
    "manifest": "b" * 64, "commit": "b" * 64, "files": 1,
    "directories": 1, "links": 0, "bytes": 3}}))
"""

# Only a temporary test bundle contains this wrapper. Keep the app's endpoint
# validation intact, then route its SDK exclusively to Moto on loopback.
LOOPBACK = """
import os, sys
from pathlib import Path
def require_loopback(event, args):
    if event == "socket.getaddrinfo" and args[0] != "127.0.0.1":
        raise AssertionError("Unexpected DNS request")
    if event == "socket.connect" and args[1][0] != "127.0.0.1":
        raise AssertionError("Unexpected outbound connection")
sys.addaudithook(require_loopback)
sys.path.insert(0, str(Path(__file__).parent))
import test_subject as helper

assert sys.argv[1] == "--home" and sys.argv[3:] == ["--folder"]
for marker in ("ephemeral-id", "ephemeral-secret", "ephemeral-session"):
    assert marker not in repr(sys.argv) and marker not in repr(dict(os.environ))
configure = helper.configure_sdk
def isolated(config, *args):
    assert config["endpoint"] == "https://" + "a" * 32 + ".r2.cloudflarestorage.com"
    assert config["accessKeyId"] == "ephemeral-id"
    assert config["secretAccessKey"] == "ephemeral-secret"
    assert config["sessionToken"] == "ephemeral-session"
    assert not config["initialize"]
    home = Path(sys.argv[2])
    if not home.exists():
        identity = helper.binding(config)
        helper.prepare(home, identity)
        helper.mark(home, identity + b"ready\\n")
    configure(dict(config, endpoint=LOOPBACK_URL), *args)
helper.configure_sdk = isolated
sys.exit(helper.main())
"""


def environment(root):
    return {
        "HOME": str(root),
        "CFFIXED_USER_HOME": str(root),
        "TMPDIR": str(root),
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        "LANG": "en_US.UTF-8",
        "ASTRA_TEST_PYTHON": sys.executable,
    }


@unittest.skipUnless(sys.platform == "darwin", "requires the macOS SDK and Swift")
class FolderDesktop(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        build = tempfile.TemporaryDirectory(prefix="astra-folder-build-")
        cls.addClassCleanup(build.cleanup)
        root = Path(build.name).resolve()
        cls.checks = root / "checks"
        subprocess.run(
            [
                "xcrun",
                "--sdk",
                "macosx",
                "swiftc",
                "-swift-version",
                "5",
                "-parse-as-library",
                "-warnings-as-errors",
                "-target",
                f"{platform.machine()}-apple-macosx14.0",
                SWIFT / "WorkspaceAPI.swift",
                SWIFT / "Helpers.swift",
                SWIFT / "R2Account.swift",
                SWIFT / "FolderClient.swift",
                ROOT / "mac/Tests/FolderChecks.swift",
                "-o",
                cls.checks,
            ],
            cwd=root,
            env=environment(root),
            check=True,
            timeout=240,
        )

    def exercise(self, *, cloud):
        temp = tempfile.TemporaryDirectory(prefix="astra-folder-client-")
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        profile = root / "Profile"
        workspace = root / "Astra FS.app/Contents/Resources/Workspace"
        source = root / "Input + folder/node_modules"
        node_fixture(source)
        initial = root / "initial"
        initial.mkdir()
        (initial / "keep").write_bytes(b"existing workspace")
        bad = root / "Malformed/scripts/astra_folder.py"
        bad.parent.mkdir(parents=True)
        bad.write_text(MALFORMED)
        subprocess.run(
            ["bash", ROOT / "mac/Local/package.sh", workspace],
            check=True,
            timeout=20,
            env=environment(root),
        )
        workspace_store = (
            repository(root, s3=True)
            if cloud
            else contextlib.nullcontext((Repo(profile / "objects"), {}))
        )
        with workspace_store as (repo, _):
            original = repo.push("main", initial)
            args = [self.checks]
            if cloud:
                import boto3

                endpoint = repo.io.store.client.meta.endpoint_url
                self.assertRegex(endpoint, r"^http://127\.0\.0\.1:[0-9]+$")
                (workspace / "SDK").symlink_to(
                    Path(boto3.__file__).resolve().parents[1], target_is_directory=True
                )
                shutil.copyfile(ROOT / "mac/Local/r2.py", workspace / "test_subject.py")
                shutil.copyfile(ROOT / "mac/Local/r2_meter.py", workspace / "r2_meter.py")
                (workspace / "r2.py").write_text(LOOPBACK.replace("LOOPBACK_URL", repr(endpoint)))
                args.append("--loopback")
            p = subprocess.run(
                args,
                cwd=root,
                env=environment(root),
                timeout=120,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertNotIn("ephemeral-secret", p.stdout + p.stderr)
            self.assertRegex(p.stdout, r"^[a-f0-9]{64}\n$")
            head = repo.snapshot()
            self.assertEqual(head.id, p.stdout.strip())
            self.assertEqual(head.commit["parents"], [original.id])
            self.assertEqual(head.read("keep"), b"existing workspace")
            folder = "Projects/demo + #/node_modules/"
            self.assertEqual(head.entry(folder + TOOL)["target"], "../" + PACKAGE + "/cli.js")
            self.assertEqual(head.read(folder + PACKAGE + "/cli.js"), CLI.encode())
            self.assertEqual((root / "Fresh recovery" / TOOL).read_text(), CLI)
            self.assertEqual((source / TOOL).read_text(), CLI)
            self.assertFalse((profile / "unsafe").exists())
            self.assertFalse(list(root.glob(".astra-folder-*")))
            if cloud:
                for path in profile.rglob("*"):
                    if path.is_file():
                        self.assertNotIn(b"ephemeral-secret", path.read_bytes())

    def test_disposable_local_workspace(self):
        self.exercise(cloud=False)

    @unittest.skipUnless(
        os.environ.get("DRIFT_TEST_MOTO") == "1",
        "set DRIFT_TEST_MOTO=1 with boto3 and Moto installed",
    )
    def test_disposable_s3_workspace(self):
        self.exercise(cloud=True)


if __name__ == "__main__":
    unittest.main()
