"""A bad range after playback starts must stop the desktop MovieSession."""

import os
import platform
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from test_playback_latency import Gateway


class LateFault(Gateway):
    def send_header(self, keyword, value):
        if keyword == "Content-Length":
            self.body_bytes = int(value)
        if keyword == "X-Astra-SHA256":
            try:
                self.server.arm.unlink()
            except FileNotFoundError:
                pass
            else:
                # Preserve the pinned version, range, body length and digest format.
                value = ("1" if value[0] == "0" else "0") + value[1:]
                self.server.corrupted.append(self.body_bytes)
        super().send_header(keyword, value)


@unittest.skipUnless(sys.platform == "darwin", "Requires macOS and AVFoundation")
class MovieFailure(unittest.TestCase):
    def test_late_corrupt_response(self):
        with tempfile.TemporaryDirectory(prefix="astra-fault-") as folder:
            home = Path(folder)
            env = dict(HOME=folder, CFFIXED_USER_HOME=folder, TMPDIR=folder, PATH=os.environ["PATH"],
                       LANG="en_US.UTF-8", NO_PROXY="127.0.0.1,localhost,::1")

            def run(*args, timeout=120):
                return subprocess.run(args, cwd=home, env=env, check=True, text=True,
                                      stdout=subprocess.PIPE, timeout=timeout).stdout

            mac = HERE.parent
            with tempfile.TemporaryDirectory(dir=home) as modules:
                run(
                    "xcrun", "swiftc", "-parse-as-library", "-swift-version", "5", "-warnings-as-errors",
                    "-target", f"{platform.machine()}-apple-macosx14.0", "-whole-module-optimization",
                    "-module-cache-path", modules,
                    *sorted((mac / "Playback/Sources").glob("*.swift")),
                    *(mac / f"App/{name}.swift" for name in ("Helpers", "R2Account", "FolderClient",
                                                             "Offline", "Workspace", "WorkspaceAPI",
                                                             "FileLink", "Preview")),
                    HERE / "MovieFailureChecks.swift", "-o", home / "checks",
                )
            run(
                "ffmpeg", "-n", "-loglevel", "error", "-nostdin",
                "-f", "lavfi", "-i", "testsrc2=size=480x270:rate=24:duration=20",
                "-f", "lavfi", "-i", "anoisesrc=c=pink:d=20:r=48000:s=405:a=0.001",
                "-c:v", "libx264", "-preset", "ultrafast", "-threads:v", "2", "-pix_fmt", "yuv420p",
                "-b:v", "2048k", "-g", "48", "-bf", "2", "-c:a", "aac", "-b:a", "96k", "movie.mp4",
            )
            with (home / "movie.mp4").open("rb") as stream, ThreadingHTTPServer(("127.0.0.1", 0), LateFault) as server:
                server.daemon_threads = False
                server.fd = stream.fileno()
                server.size = os.fstat(server.fd).st_size
                server.invalid = threading.Event()
                server.responses = []
                server.arm = home / "corrupt-next"
                server.corrupted = []
                thread = threading.Thread(target=server.serve_forever, args=(0.02,))
                thread.start()
                try:
                    rejected = int(run("./checks", str(server.server_port), str(server.size), timeout=30))
                finally:
                    server.shutdown()
                    thread.join()
            self.assertFalse(server.invalid.is_set())
            self.assertGreater(rejected, 0)
            self.assertEqual(server.corrupted, [rejected])


if __name__ == "__main__":
    unittest.main(verbosity=2)
