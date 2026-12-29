"""Headless desktop-to-helper integration. Requires macOS, Swift 6 and FFmpeg."""

import contextlib
import http.client
import json
import platform
import plistlib
import random
import select
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
MAC = HERE.parent
EXTERNAL_EJECT = "--external-eject" in sys.argv
HOME_MOUNT = "--home-mount" in sys.argv
sys.path.insert(0, str(HERE))
from test_workspace_api import gateway


def build(home, env, *, live=False):
    # Keep the actual Info.plist and helper layout. The test main runs directly,
    # without asking Launch Services to register a second copy of the app.
    contents = home / "Finder Test.app/Contents"
    (contents / "Helpers").mkdir(parents=True)
    (contents / "MacOS").mkdir()
    plist = (MAC / "Packaging/Info.plist").read_bytes()
    (contents / "Info.plist").write_bytes(plist)
    app = contents / "MacOS" / plistlib.loads(plist)["CFBundleExecutable"]

    def compile_swift(version, sources, out):
        subprocess.run(
            [
                "xcrun",
                "--sdk",
                "macosx",
                "swiftc",
                "-swift-version",
                version,
                "-warnings-as-errors",
                "-parse-as-library",
                "-target",
                f"{platform.machine()}-apple-macosx14.0",
                "-D",
                "ASTRA_FINDER_TEST",
                *(["-O"] if HOME_MOUNT else []),
                *sources,
                "-o",
                out,
            ],
            env=env,
            cwd=home,
            check=True,
            timeout=240,
        )

    finder = MAC / "Finder"
    compile_swift(
        "6",
        [*sorted((finder / "Sources").glob("*.swift")), finder / "Finder.swift"],
        contents / "Helpers/astra-finder",
    )
    if HOME_MOUNT:
        subprocess.run(
            [
                "/usr/bin/codesign",
                "--force",
                "--sign",
                "-",
                "--options",
                "runtime",
                "--timestamp=none",
                "--identifier",
                "dev.astrafs.desktop.findertest",
                contents / "Helpers/astra-finder",
            ],
            env=env,
            cwd=home,
            check=True,
            timeout=30,
        )
    compile_swift(
        "5",
        [MAC / "App" / name for name in ("WorkspaceAPI.swift", "Helpers.swift", "R2Account.swift")]
        + ([MAC / "App/FolderClient.swift", MAC / "App/Workspace.swift", MAC / "App/Offline.swift", MAC / "Drive/DesktopChecks.swift"] if live else
           [MAC / "App/FileLink.swift", finder / "Sources/Snapshot.swift", HERE / "FinderDesktopChecks.swift"]),
        app,
    )
    return app


def meter(home, port):
    token = (home / "tokens/viewer.token").read_text().strip()
    with contextlib.closing(http.client.HTTPConnection("127.0.0.1", port, timeout=5)) as conn:
        conn.request("GET", "/v1/meter", headers={"Authorization": "Bearer " + token})
        return json.loads(conn.getresponse().read())


def mounts(root):
    result = subprocess.run(
        ["/sbin/mount", "-t", "webdav"], capture_output=True, text=True, check=True, timeout=8
    )
    return [line for line in result.stdout.splitlines() if f" on {root}/" in line]


@contextlib.contextmanager
def controller(home, env, app, port):
    # Keep the entire mount subtree outside all TemporaryDirectory cleanup.
    # Only the production helper owns the mount and ejects its own volume.
    if HOME_MOUNT:
        # Exercise NetFS's home-directory policy on a hidden sibling. The test
        # binary rejects the real user home and never opens an existing workspace.
        scratch = Path(tempfile.mkdtemp(prefix=".astra-mount-", dir=Path.home())).resolve()
    else:
        scratch = Path(tempfile.mkdtemp(prefix="astra-mount-", dir="/private/tmp")).resolve()
    owned = scratch / ".astra-fs/Sidebar/Astra FS"
    shortcut = owned / "Connect to Astra FS.astradrive"
    isolated = env | {
        "TMPDIR": str(scratch),
        "HOME": str(scratch),
        "CFFIXED_USER_HOME": str(scratch),
    }
    helper = app.parent.parent / "Helpers/astra-finder"

    def prepare():
        result = subprocess.run(
            [helper, "--prepare-sidebar"],
            stdin=subprocess.DEVNULL,
            env=isolated,
            capture_output=True,
            check=True,
            timeout=5,
        )
        if json.loads(result.stdout) != {"path": str(owned)}:
            raise RuntimeError("Unexpected Favorites folder")
        if shortcut.read_bytes() != b'{"action":"connect","v":1}':
            raise RuntimeError("Unexpected drive shortcut contents")
        return owned.stat().st_ino, shortcut.stat().st_ino

    try:
        identity = prepare()
        with subprocess.Popen(
            [app, f"http://127.0.0.1:{port}"],
            cwd=home,
            env=isolated,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        ) as process:
            try:
                if not select.select([process.stdout], [], [], 75)[0]:
                    raise TimeoutError("Desktop helper did not report a volume")
                line = process.stdout.readline()
                if not line:
                    raise RuntimeError("Desktop test stopped before reporting its mount")
                report = json.loads(line)
                volume = Path(report["volume"])
                if volume.parent != owned or not volume.name.startswith("Drive-"):
                    raise RuntimeError("Unexpected mount path")
                if prepare() != identity:
                    raise RuntimeError("Mounted drive replaced the Favorites folder")
                yield report, owned
                process.communicate(b"read-eject\n" if EXTERNAL_EJECT else b"read\n", timeout=30)
                if process.returncode:
                    raise RuntimeError("Desktop test failed after mounting")
                if volume.exists() or not shortcut.exists() or prepare() != identity:
                    raise RuntimeError("Eject must preserve the Favorites folder and shortcut")
            finally:
                if process.poll() is None:
                    process.stdin.close()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.terminate()
                        process.wait(timeout=10)
    finally:
        # If the controller was interrupted, allow the helper's parent-exit
        # watcher time to unmount. Never recursively remove a volume.
        deadline = time.monotonic() + 20
        while mounts(owned) and time.monotonic() < deadline:
            time.sleep(0.1)
        if mounts(owned):
            raise RuntimeError(f"A temporary Finder volume still needs ejection under {owned}")
        with contextlib.suppress(FileNotFoundError):
            shortcut.unlink()
        for path in (owned, owned.parent, owned.parent.parent, scratch):
            with contextlib.suppress(FileNotFoundError):
                path.rmdir()


@unittest.skipUnless(sys.platform == "darwin", "Requires macOS and NetFS")
class DesktopLinks(unittest.TestCase):
    def test_document_declaration(self):
        plist = plistlib.loads((MAC / "Packaging/Info.plist").read_bytes())
        self.check_document_type(plist, "dev.astrafs.drive-link", "astradrive")
        self.assertNotIn("astrafile", plistlib.dumps(plist).decode())

    def check_document_type(self, plist, identifier, suffix):
        declaration = next(
            item
            for item in plist["UTExportedTypeDeclarations"]
            if item["UTTypeIdentifier"] == identifier
        )
        self.assertIn("public.json", declaration["UTTypeConformsTo"])
        self.assertEqual(
            declaration["UTTypeTagSpecification"]["public.filename-extension"], [suffix]
        )
        handler = next(
            item
            for item in plist["CFBundleDocumentTypes"]
            if identifier in item["LSItemContentTypes"]
        )
        self.assertEqual(handler["CFBundleTypeRole"], "Viewer")
        self.assertEqual(handler["LSHandlerRank"], "Owner")

    def test_mount_and_resolve(self):
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            self.skipTest("Generating the local movie fixture requires FFmpeg")
        with tempfile.TemporaryDirectory(prefix="astra-finder-client-") as folder:
            home = Path(folder)
            env = {
                "HOME": folder,
                "CFFIXED_USER_HOME": folder,
                "TMPDIR": folder,
                "LANG": "en_US.UTF-8",
                "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
                "NO_PROXY": "127.0.0.1,localhost,::1",
            }
            app = build(home, env)
            large = (8 << 20) + 37
            (home / "payload").write_bytes(random.Random(39).randbytes(large))
            (home / "tiny").write_bytes(b"small test fixture")
            subprocess.run(
                [
                    ffmpeg,
                    "-nostdin",
                    "-v",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc2=size=320x180:rate=12:duration=2",
                    "-an",
                    "-c:v",
                    "libx264",
                    "-threads:v",
                    "1",
                    "-movflags",
                    "+faststart",
                    "movie.mov",
                ],
                env=env,
                cwd=home,
                check=True,
                timeout=20,
            )
            movie = (home / "movie.mov").stat().st_size
            self.assertLess(movie, 8 << 20)
            with gateway(home, env) as port:
                with controller(home, env, app, port) as (report, owned):
                    volume = Path(report["volume"])
                    self.assertEqual(owned.name, "Astra FS")
                    self.assertEqual(owned.stat().st_mode & 0o777, 0o700)
                    self.assertRegex(volume.name, r"^Drive-[A-F0-9-]{36}$")
                    self.assertEqual(report["links"], 4)
                    self.assertNotEqual(report["commit"], (home / "objects/refs/main").read_text())
                    rows = mounts(owned)
                    self.assertEqual(len(rows), 1)
                    self.assertIn(f" on {volume} ", rows[0])
                    for flag in ("read-only", "noexec", "nodev", "nosuid"):
                        self.assertIn(flag, rows[0])
                    self.assertNotIn("nobrowse", rows[0])
                    source = urlsplit(rows[0].split()[0])
                    self.assertEqual((source.hostname, source.path), ("127.0.0.1", "/Astra%20FS/"))
                    self.assertEqual(
                        (source.scheme, source.query, source.fragment), ("http", "", "")
                    )
                    self.assertIsNone(source.username)
                    self.assertIsNone(source.password)
                    counts = meter(home, port)
                    self.assertEqual(counts["file_bytes"], 0)
                    self.assertEqual(counts["whole_files"], 0)
                self.assertFalse(volume.exists())
                counts = meter(home, port)
                self.assertEqual(
                    (counts["file_bytes"], counts["ranges"], counts["whole_files"]), (5120, 2, 0)
                )
            reads = [json.loads(line) for line in (home / "trace").read_text().splitlines()]
            self.assertEqual(
                [(r["offset"], r["length"], r["size"]) for r in reads],
                [(large - 4096, 4096, large), (movie - 1024, 1024, movie)],
            )
            print(
                f"4 links, 0 B on mount and projection, 4096/{large} B asset + 1024/{movie} B movie, ejected"
            )


if __name__ == "__main__":
    if EXTERNAL_EJECT:
        sys.argv.remove("--external-eject")
    if HOME_MOUNT:
        sys.argv.remove("--home-mount")
    unittest.main()
