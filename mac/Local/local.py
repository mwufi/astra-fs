"""Child process for Astra's private, offline personal workspace on macOS."""

from __future__ import annotations

import contextlib
import errno
import fcntl
import json
import os
import select
import shutil
import signal
import socket
import stat
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent
MARKER = b"Astra FS local workspace v1\n"
GUIDE = """# Your first workspace

Files saved here stay on this Mac and use its disk space. Each successful upload
creates a version on the current branch. Connect to a remote gateway to use cloud storage.

{preview}## Try the agent CLI

Keep the local workspace open. Use Copy Agent Setup in the app, or run these
commands from a trusted Astra FS checkout on this Mac while the app is connected.

```sh
local_home="$HOME/Library/Application Support/Astra FS/Local"
export ASTRA_URL="http://127.0.0.1:$(cat "$local_home/access/port")"
export ASTRA_TOKEN_FILE="$local_home/access/agent.token"
python3 scripts/astra.py ls
python3 scripts/astra.py get "Getting Started.md" --offset 0 --length 64
```

To publish a file, replace my-clip.mp4 with your own movie. Choose a new name
for the destination if you want to keep the current version visible.

```sh
python3 scripts/astra.py push my-clip.mp4 Movies/my-clip.mp4 -m "Add a clip"
```

Refresh the branch in the app to see the new commit. The port changes on launch.
Keep the token private and use a separate gateway for agents on other machines.
"""


class AlreadyOpen(Exception):
    pass


def check_private(path, *, directory=False):
    info = path.lstat()
    valid = (
        stat.S_ISDIR(info.st_mode)
        if directory
        else (stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
    )
    if not valid or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError("unsafe workspace entry")


def sync(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def create_access(access):
    from scripts import astra_auth

    if astra_auth.main(
        ["init", "--auth-file", str(access / "clients.json"), "--output-dir", str(access)]
    ):
        raise ValueError("credential setup failed")


@contextlib.contextmanager
def publish_port(access, server):
    # A crash can leave an obsolete port file. Publish the new port
    # atomically under the home lock before announcing readiness.
    port = access / "port"
    if os.path.lexists(port):
        check_private(port)
        with port.open("rb") as stream:
            previous = stream.read(7)
        if (
            not previous.endswith(b"\n")
            or not previous[:-1].isdigit()
            or not 1 <= int(previous) <= 65535
        ):
            raise ValueError("unexpected port file")
    fd, temporary = tempfile.mkstemp(dir=access, prefix=".port-")
    try:
        with os.fdopen(fd, "w") as stream:
            stream.write(f"{server.server_port}\n")
        os.replace(temporary, port)
        yield server
    finally:
        Path(temporary).unlink(missing_ok=True)
        port.unlink(missing_ok=True)


def prepare(home):
    """Publish the complete seed by rename. A populated directory always wins."""
    from reference.driftfs.repo import Repo

    if os.path.lexists(home):
        check_private(home, directory=True)
        if any(home.iterdir()):
            return
    home.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".astra-setup-", dir=home.parent) as tmp:
        ready = Path(tmp) / "workspace"
        ready.mkdir(mode=0o700)
        (ready / "state").mkdir(mode=0o700)
        create_access(ready / "access")
        sample = Path(tmp) / "example"
        (sample / "Movies").mkdir(parents=True)
        (sample / "Projects").mkdir()
        preview = ""
        movie = ROOT / "Tide.mp4"
        if os.path.lexists(movie):
            if not stat.S_ISREG(movie.lstat().st_mode):
                raise ValueError("invalid bundled sample")
            shutil.copyfile(movie, sample / "Movies/Tide.mp4")
            preview = (
                "Open **Movies/Tide.mp4** and jump to 12 seconds to see the night sky. "
                "This example was added when the workspace was created.\n\n"
            )
        (sample / "Getting Started.md").write_text(GUIDE.format(preview=preview), encoding="utf8")
        Repo(ready / "objects").push("main", sample, message="Start your local workspace")
        with (ready / ".astra-local").open("xb") as stream:
            stream.write(MARKER)
            stream.flush()
            os.fsync(stream.fileno())
        sync(ready)
        try:
            ready.rename(home)
        except OSError as exc:
            if exc.errno not in (errno.EEXIST, errno.ENOTEMPTY):
                raise
        sync(home.parent)


def engine_options():
    """Resolve the bundled engine without trusting the caller's PATH or home."""
    marker = ROOT / "blood-engine"
    if not marker.exists() and not marker.is_symlink():
        return ["--reference"]
    contents = ROOT.parent.parent
    binary = contents / "Helpers/drift"
    if (
        marker.is_symlink()
        or not marker.is_file()
        or marker.read_bytes() != b"drift\n"
        or contents.name != "Contents"
        or ROOT.parent.name != "Resources"
        or binary.parent.is_symlink()
        or binary.is_symlink()
        or not binary.is_file()
        or not os.access(binary, os.X_OK)
    ):
        raise ValueError("invalid packaged Blood engine")
    return ["--bin", str(binary)]


@contextlib.contextmanager
def workspace(home):
    from scripts import astra_auth, astra_gateway

    prepare(home)
    lock = os.open(home, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise AlreadyOpen from None
        check_private(home, directory=True)
        for folder in ("objects", "state", "access"):
            check_private(home / folder, directory=True)
        marker = home / ".astra-local"
        check_private(marker)
        with marker.open("rb") as stream:
            if stream.read(len(MARKER) + 1) != MARKER:
                raise ValueError("unrecognized workspace")
        access = home / "access"
        auth = access / "clients.json"
        token = access / "agent.token"
        check_private(token)
        with token.open("rb") as stream:
            who = astra_auth.authenticate(
                auth, "Bearer " + stream.read(256).decode("ascii").strip()
            )
        if who is None or who.name != "agent" or not who.can_write("main", "Movies"):
            raise ValueError("missing local identity")
        args = astra_gateway.options(
            [
                *engine_options(),
                "--store",
                str(home / "objects"),
                "--auth-file",
                str(auth),
                "--state",
                str(home / "state"),
                "--port",
                "0",
            ]
        )
        with astra_gateway.serve(args) as server:
            server.origin.resolve("main")
            with publish_port(access, server):
                yield server
    finally:
        os.close(lock)


def serve(server, stopping, *, report=None):
    # Interrupt idle HTTP connections before waiting for workers, closing
    # the database and releasing the lock.
    guard = threading.Lock()
    active = set()
    closing = False

    class Session(server.RequestHandlerClass):
        def handle(self):
            with guard:
                if closing:
                    return
                active.add(self.connection)
            try:
                super().handle()
            finally:
                with guard:
                    active.discard(self.connection)

    server.RequestHandlerClass = Session
    server.timeout = 0.1
    os.write(1, (json.dumps({"port": server.server_port}) + "\n").encode())
    try:
        while not stopping.is_set():
            ready, _, _ = select.select([0, server], [], [], 0.1)
            if 0 in ready and not os.read(0, 4096):
                break
            if server in ready:
                server.handle_request()
            server.service_actions()
            if report is not None:
                report()
    finally:
        with guard:
            closing = True
            for conn in active:
                with contextlib.suppress(OSError):
                    conn.shutdown(socket.SHUT_RDWR)


def main():
    if sys.version_info < (3, 10):  # noqa: UP036 - Older Macs can start a system Python.
        return "Python 3.10 or later is required."
    if len(sys.argv) != 3 or sys.argv[1] != "--home" or not sys.argv[2]:
        return "Expected --home and a private workspace directory."
    os.umask(0o077)
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(ROOT))
    stopping = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stopping.set())
    try:
        # Keep the process protocol independent of CLI output and diagnostics.
        with (
            open(os.devnull, "w") as sink,
            contextlib.redirect_stdout(sink),
            contextlib.redirect_stderr(sink),
        ):
            path = Path(sys.argv[2]).absolute()
            if path.resolve().is_relative_to(ROOT):
                raise ValueError("workspace inside application resources")
            with workspace(path) as server:
                if not stopping.is_set():
                    serve(server, stopping)
    except AlreadyOpen:
        return "This local workspace is already open."
    except Exception:  # noqa: BLE001 - Never expose a child traceback to the app.
        return "Could not open the private local workspace."


if __name__ == "__main__":
    sys.exit(main())
