"""Exercise the Swift R2 and working-folder helpers through a disposable .app.

Run in a Moto server and boto3 environment with a trusted native binary:
DRIFT_TEST_MOTO=1 DRIFT_BIN=/path/to/drift python3 -IB mac/Local/test_r2_desktop.py
"""

import os
import platform
import plistlib
import shutil
import subprocess
import sys
import unittest
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parents[1])]
import test_r2

from reference.driftfs.repo import Repo
from reference.driftfs.store import S3Store

BINARY = os.getenv("DRIFT_BIN")

# Only the temporary bundle sees this launcher. Keep both profile validators and
# the on-disk profile identity intact. Redirect only the SDK's network endpoint.
LOOPBACK = """
import os, sys, tempfile
from pathlib import Path
def guard(event, args):
    if event == "socket.getaddrinfo" and args[0] != "127.0.0.1":
        raise AssertionError("Unexpected DNS request")
    if event == "socket.connect" and isinstance(args[1], tuple) and args[1][0] != "127.0.0.1":
        raise AssertionError("Unexpected network request")
sys.addaudithook(guard)
sys.path.insert(0, str(Path(__file__).parent))
import local, subject
tempfile.tempdir = str(Path.cwd())
configure, serve = subject.configure_sdk, local.serve
def isolated(config, meter):
    for key in ("accessKeyId", "secretAccessKey", "sessionToken"):
        assert config[key] not in repr(sys.argv) + repr(dict(os.environ))
    configure(dict(config, endpoint=MOTO_URL), meter)
def native(server, stopping, *, report):
    assert server.storage_meter()["engine"] == "blood" and report is not None
    serve(server, stopping, report=report)
subject.configure_sdk, local.serve = isolated, native
sys.exit(subject.main())
"""


@unittest.skipUnless(sys.platform == "darwin" and BINARY and os.getenv("DRIFT_TEST_MOTO") == "1",
                     "requires macOS, DRIFT_BIN and opt-in loopback Moto")
class DesktopR2(unittest.TestCase):
    def bundle(self, root, endpoint, env):
        import boto3

        self.assertRegex(endpoint, r"^http://127\.0\.0\.1:[0-9]+$")
        contents = root / "Astra FS.app/Contents"
        package = contents / "Resources/Workspace"
        subprocess.run(["bash", HERE / "package.sh", package], env=env, check=True, timeout=20)
        # Use the test environment's SDK without invoking pip or fetching wheels.
        (package / "SDK").symlink_to(Path(boto3.__file__).resolve().parents[1], target_is_directory=True)
        for name in ("r2_meter.py", "r2_native.py"):
            shutil.copyfile(HERE / name, package / name)
        shutil.copyfile(HERE / "r2.py", package / "subject.py")
        (package / "r2.py").write_text(LOOPBACK.replace("MOTO_URL", repr(endpoint)))
        drift = contents / "Helpers/drift"
        drift.parent.mkdir()
        shutil.copyfile(BINARY, drift)
        drift.chmod(0o755)
        (package / "blood-engine").write_bytes(b"drift\n")

        info = plistlib.loads((HERE.parent / "Packaging/Info.plist").read_bytes())
        info["CFBundleIdentifier"] = "dev.astrafs.r2-test." + uuid.uuid4().hex
        for key in ("CFBundleURLTypes", "CFBundleDocumentTypes", "UTExportedTypeDeclarations"):
            info.pop(key, None)
        (contents / "Info.plist").write_bytes(plistlib.dumps(info))
        app = contents / "MacOS" / info["CFBundleExecutable"]
        app.parent.mkdir()
        sources = [HERE.parent / "App" / f"{name}.swift"
                   for name in ("Helpers", "Offline", "Workspace", "WorkspaceAPI", "R2Account", "FolderClient")]
        subprocess.run(
            ["xcrun", "swiftc", "-swift-version", "5", "-warnings-as-errors", "-parse-as-library",
             "-target", f"{platform.machine()}-apple-macosx14.0", "-module-cache-path", root / "modules",
             *sources, HERE / "R2DesktopChecks.swift", "-o", app],
            env=env, cwd=root, check=True, timeout=180,
        )
        return app

    def test_connect_edit_disconnect_and_resume(self):
        lab = test_r2.Packaged()
        self.addCleanup(lab.doCleanups)
        lab.setUp()
        root = lab.root
        home = root / "home"
        home.mkdir(mode=0o700)
        (home / "Library/Preferences").mkdir(parents=True, mode=0o700)
        env = {"HOME": str(home), "CFFIXED_USER_HOME": str(home), "TMPDIR": str(root),
               "LANG": "en_US.UTF-8", "PATH": "/usr/bin:/bin:/usr/sbin:/sbin"}
        app = self.bundle(root, lab.s3.meta.endpoint_url, env)
        config = dict(test_r2.CONFIG, prefix="isolated/desktop-" + uuid.uuid4().hex)
        markers = [config[k].encode() for k in ("accessKeyId", "secretAccessKey", "sessionToken")]
        # A separate Python reader sees only the object store, never the desktop cache.
        store = S3Store(config["bucket"], config["prefix"], endpoint_url=lab.s3.meta.endpoint_url)
        seed = root / "seed"
        (seed / "work").mkdir(parents=True)
        (seed / "work/sample.bin").write_bytes(b"seed\0" * 8192)
        previous = Repo(store).push("main", seed).id
        lab.meter.take()

        def sample():
            note, = (home / ".astra-fs/Offline").glob("*/Astra Offline/sample.bin")
            return note

        for phase, payload in [("edit", bytes(range(256)) * 521), ("resume", b"offline\0" * 8193)]:
            if phase == "edit":
                (root / "edit.bin").write_bytes(payload)
            else:
                sample().write_bytes(payload)
                self.assertEqual(Repo(store).head("main")[0], previous)
            result = subprocess.run([app, phase], env=env, cwd=root, input=test_r2.line(config),
                                    capture_output=True, check=False, timeout=100)
            self.assertFalse(any(key in result.stdout + result.stderr for key in markers))
            self.assertEqual(result.returncode, 0, result.stderr)
            writes = [e for e in lab.meter.take() if e.method == "PUT" and e.key.endswith("/refs/main")]
            self.assertEqual(len(writes), 1)
            self.assertTrue(writes[0].match)
            self.assertEqual(writes[0].status, 200)
            head = Repo(store).snapshot()
            self.assertEqual(result.stdout, (head.id + "\n").encode())
            self.assertEqual(head.commit["parents"], [previous])
            self.assertEqual(head.read("work/sample.bin"), payload)
            previous = head.id
            self.assertEqual(sample().read_bytes(), payload)
        self.assertFalse((home / ".astra-fs/Sidebar").exists())
        for path in home.rglob("*"):
            if path.is_file():
                blob = path.read_bytes()
                self.assertFalse(any(key in blob for key in markers), path)


if __name__ == "__main__":
    unittest.main(verbosity=2)
