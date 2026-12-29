"""macOS drive child. Only a private pipe carries the workspace grant."""

from __future__ import annotations

import argparse
import contextlib
import errno
import fcntl
import hashlib
import json
import os
import pwd
import signal
import stat
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
if not (HERE / "astra.py").is_file() and HERE.parent.name == "mac":
    sys.path.insert(1, str(HERE.parents[1] / "scripts"))

import astra
from filesystem import FileSystem
from journal import private_folder
from nfs import Volume, _mountinfo, _open_private_dir, _private_dir

NAME = "Astra FS"
SHORTCUT = "Connect to Astra FS.astradrive"
MARKER = b'{"action":"connect","v":1}'


@contextlib.contextmanager
def sidebar(root):
    """Only cover an owned, empty shortcut folder. Never hide a user's files."""
    parent = root / "Sidebar"
    favorite = parent / NAME
    point = favorite / "Files"
    _private_dir(root)
    _private_dir(parent)
    fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW_ANY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if _mountinfo(favorite) is not None or _mountinfo(point) is not None:
            raise OSError(errno.EBUSY, "A drive is connected")
        _private_dir(favorite)
        if set(os.listdir(favorite)) - {"Files", ".DS_Store"}:
            raise PermissionError("Unexpected item outside the Files volume")
        _private_dir(point)
        names = set(os.listdir(point))
        if SHORTCUT not in names or names - {SHORTCUT, ".DS_Store"}:
            raise PermissionError("Unexpected item in the drive folder")
        for name in names:
            path = point / name
            info = path.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or info.st_nlink != 1):
                raise PermissionError("Unexpected file in the drive folder")
        item = os.open(point / SHORTCUT, os.O_RDONLY | os.O_NOFOLLOW_ANY | os.O_NONBLOCK)
        try:
            info = os.fstat(item)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600
                    or os.read(item, 256) != MARKER):
                raise PermissionError("Unexpected drive shortcut")
        finally:
            os.close(item)
        yield point
    finally:
        os.close(fd)


def favorite_state(directory):
    """Inspect only names beside the mount from a pre-mount local directory fd."""
    try:
        found = False
        with os.scandir(directory) as items:
            for item in items:
                # No stat, child path resolution or symlink traversal.
                if item.name == "Files":
                    found = True
                elif item.name != ".DS_Store":
                    return "outside"
        return "clear" if found else "unavailable"
    except OSError:
        # A local Finder warning must never interrupt servicing the drive.
        return "unavailable"


def journal_folder(root, api, ref, personal):
    if personal and not api.origin.startswith("http://127.0.0.1:"):
        raise PermissionError("Expected the local workspace")
    # The personal gateway uses a fresh port each launch. The grant is bound
    # to the workspace and remains stable. Never reapply edits across grants.
    identity = ("personal-v1" if personal else api.origin, ref, api.token)
    key = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
    return private_folder(root / "Changes") / key


class Sync:
    def __init__(self, fs):
        self.fs = fs
        self.retrying = False
        self.draining = threading.Event()
        self.thread = threading.Thread(target=self._work, name="Astra sync", daemon=True)

    def _work(self):
        failures = 0
        while True:
            closing = self.draining.is_set()
            self.fs.changed.clear()
            try:
                published = self.fs.synchronize(force=closing)
            except (astra.Conflict, BlockingIOError):
                if closing:
                    return
                self.draining.wait(0.25)
                continue
            except Exception:  # noqa: BLE001 - keep serving the mounted volume on a failed sync
                # Refuse to acknowledge an error as a successful save. The next
                # pass starts from the durable journal and an authoritative head.
                self.retrying = True
                if closing:
                    return
                failures = min(5, failures + 1)
                self.draining.wait(2 ** (failures - 1))
                continue
            failures = 0
            self.retrying = False
            if closing and not published:
                return
            if not published and not self.draining.is_set() and self.fs.changed.wait(0.8):
                # Coalesce bursts of kernel writes into one check.
                self.draining.wait(0.25)

    def finish(self):
        self.draining.set()
        self.fs.changed.set()
        if self.thread.ident is not None:
            self.thread.join(15)
        if not self.thread.is_alive():
            pending = self.fs.status()["pending"]
            self.fs.close()
            return pending == 0
        # If the network is unavailable the durable journal remains intact.
        # A daemon thread cannot hold an ejected drive or the app open.
        return False


def serve(root, api, ref, personal, stop, report, parent):
    with sidebar(root) as point, _open_private_dir(point.parent) as favorite_fd:
        fs = FileSystem(api, ref, journal_folder(root, api, ref, personal))
        volume = Volume(fs, fs.writable, browse=False)
        sync = Sync(fs)
        busy = False
        retry_at = 0.0
        check_at = 0.0
        favorite = None
        last = None
        try:
            volume.mount(point)
            sync.thread.start()
            while True:
                if parent != os.getppid():
                    stop.set()
                stopping = stop.is_set()
                try:
                    if volume.detached():
                        break
                    ejecting = stopping or not volume.mounted()
                except OSError:
                    # Failed mount-table inspection is not evidence of detach.
                    time.sleep(2)
                    continue
                now = time.monotonic()
                if stopping and now >= retry_at:
                    try:
                        if volume.poll_eject():
                            break
                        busy = False
                    except OSError as error:
                        # Failure to start umount leaves the volume live too.
                        busy = error.errno == errno.EBUSY
                        retry_at = now + 2
                ejecting = not busy and ejecting
                if not busy and not ejecting and now >= check_at:
                    favorite = favorite_state(favorite_fd)
                    check_at = now + 3
                state = dict(fs.status(), path=str(point), ref=ref,
                             retrying=sync.retrying, busy=busy, ejecting=ejecting, favorite=favorite)
                if state != last:
                    try:
                        report(state)
                        last = state
                    except BlockingIOError:
                        pass
                    except BrokenPipeError:
                        stop.set()
                if busy or ejecting:
                    time.sleep(0.4 if busy else 0.1)
                else:
                    stop.wait(0.4)
        finally:
            volume.close(wait_for_eject=True)
            try:
                if last is not None:
                    with contextlib.suppress(OSError):
                        report(dict(fs.status(), path=str(point), ref=ref,
                                    retrying=sync.retrying, busy=False, ejecting=False, draining=True))
            finally:
                clean = sync.finish()
        return clean


def main():
    if sys.platform != "darwin" or os.geteuid() == 0 or os.getuid() != os.geteuid():
        raise PermissionError("Expected a Mac user session")
    parser = argparse.ArgumentParser()
    parser.add_argument("--origin", required=True)
    parser.add_argument("--ref", required=True)
    parser.add_argument("--personal", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    parent = os.getppid()
    stop = threading.Event()
    for name in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(name, lambda *_: stop.set())
    home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    token = sys.stdin.buffer.readline(128).rstrip(b"\n").decode("ascii")
    api = astra.Gateway.session(args.origin, token)
    os.set_blocking(1, False)

    def report(state):
        line = json.dumps(state, separators=(",", ":")).encode() + b"\n"
        if os.write(1, line) != len(line):
            raise BrokenPipeError()

    if not serve(home / ".astra-fs", api, args.ref, args.personal, stop, report, parent):
        sys.exit(2)


if __name__ == "__main__":
    try:
        main()
    except Exception:  # noqa: BLE001 - never expose gateway credentials in helper diagnostics
        sys.exit("The Astra drive could not connect.")
