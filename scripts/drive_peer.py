#!/usr/bin/env python3
"""One disposable Linux participant in the two-worker and Mac live-drive lab."""

from __future__ import annotations

import argparse
import contextlib
import errno
import json
import os
import select
import signal
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from astra_mount import mounted

TIMEOUT = 180
SIZE = 16 << 20
OFFSET = SIZE - 128
REQUEST = b"agent A\n"
ANSWER = b"accepted\n"
MARKER = b"From-Linux"
RETRY = {
    errno.ENOENT, errno.EAGAIN, errno.EBUSY, errno.ESTALE, errno.ENETDOWN,
    errno.ETIMEDOUT, errno.EINTR, errno.EIO,
}


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def matches(path, expected):
    with path.open("rb", buffering=0) as stream:
        return stream.read(len(expected) + 1) == expected


def missing(path):
    try:
        path.lstat()
    except FileNotFoundError:
        return True
    return False


class Peer:
    def __init__(self, role):
        self.role = role
        self.root = Path.cwd() / f"lab-drive-{role}"
        self.point = self.root / "mount"
        shared = self.point / "Shared"
        self.request = shared / "request.txt"
        self.answer = shared / "answer.txt"
        self.done = shared / "done.txt"
        self.scene = shared / "scene.bin"
        self.start = time.monotonic()
        self.step = "start"
        self.stats = {"role": role, "success": False, "retries": 0, "steps": {}}

    def wait(self, label, check):
        self.step = label
        print(f"peer {self.role}: {label}", file=sys.stderr, flush=True)
        end = time.monotonic() + TIMEOUT
        while time.monotonic() < end:
            require(self.proc.poll() is None, "mount exited before completion")
            try:
                if check():
                    self.stats["steps"][label] = round(time.monotonic() - self.start, 3)
                    return
            except OSError as exc:
                if exc.errno not in RETRY:
                    raise
                self.stats["retries"] += 1
            time.sleep(0.2)
        raise TimeoutError(f"timed out waiting for {label}")

    def create_request(self):
        try:
            fd = os.open(self.request, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
            self.created = True
        except FileExistsError:
            require(self.created, "unexpected request already exists")
            fd = os.open(self.request, os.O_RDWR | os.O_NOFOLLOW)
        with contextlib.closing(os.fdopen(fd, "r+b", buffering=0)):
            previous = os.pread(fd, len(REQUEST) + 1, 0)
            require(REQUEST.startswith(previous), "unexpected request contents")
            if previous != REQUEST:
                require(os.pwrite(fd, REQUEST, 0) == len(REQUEST), "short request write")
            os.fsync(fd)
        return True

    def finish_request(self):
        if not missing(self.done):
            require(matches(self.done, REQUEST), "unexpected rename destination")
            return missing(self.request)
        require(matches(self.request, REQUEST), "request changed before rename")
        self.request.rename(self.done)
        return matches(self.done, REQUEST) and missing(self.request)

    def marker_visible(self):
        with self.scene.open("rb", buffering=0) as stream:
            return os.pread(stream.fileno(), len(MARKER), OFFSET) == MARKER

    def edit_scene(self):
        with self.scene.open("r+b", buffering=0) as stream:
            fd = stream.fileno()
            require(os.fstat(fd).st_size == SIZE, "unexpected scene size")
            before = os.pread(fd, len(MARKER), OFFSET)
            if before != MARKER or not self.stats.get("pread_bytes"):
                require(before == b"B" * len(MARKER), "scene failed the late-read check")
                self.stats.update(pread_bytes=len(before), offset=OFFSET)
                count = os.pwrite(fd, MARKER, OFFSET)
                require(count == len(MARKER), "short scene write")
                self.stats["pwrite_bytes"] = count
            os.fsync(fd)
        return True

    def remove_answer(self):
        if not missing(self.answer):
            require(matches(self.answer, ANSWER), "answer changed before removal")
            self.answer.unlink()
        return missing(self.answer)

    def exercise(self):
        if self.role == "a":
            self.created = False
            self.wait("create_request", self.create_request)
            self.wait("mac_answer", lambda: matches(self.answer, ANSWER))
            self.wait("rename_request", self.finish_request)
            self.wait("marker_and_delete", lambda: self.marker_visible() and missing(self.answer))
        else:
            self.wait("linux_request", lambda: matches(self.request, REQUEST))
            self.wait("edit_scene", self.edit_scene)
            self.wait("done_and_answer",
                      lambda: matches(self.done, REQUEST) and matches(self.answer, ANSWER))
            self.wait("remove_answer", self.remove_answer)

    def run(self):
        require(os.getenv("ASTRA_BRANCH", "main") == "main", "expected the main lab branch")
        self.root.mkdir(mode=0o700)
        command = [
            sys.executable, "-IB", Path(__file__).with_name("astra_mount.py"),
            self.point, "--state-dir", self.root / "state", "--branch", "main",
        ]
        self.proc = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)
        try:
            require(select.select([self.proc.stdout], [], [], TIMEOUT)[0], "mount startup timed out")
            ready = json.loads(self.proc.stdout.readline())
            require(
                ready["mountpoint"] == str(self.point) and ready["writable"]
                and ready["pending"] == 0 and mounted(self.point), "unexpected mount state",
            )
            self.stats["opened_commit"] = ready["commit"]
            self.exercise()
        finally:
            try:
                if mounted(self.point):
                    subprocess.run(["fusermount3", "-u", self.point], stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL, check=True, timeout=TIMEOUT)
                self.stats["mount_exit"] = self.proc.wait(timeout=TIMEOUT)
            finally:
                if self.proc.poll() is None:
                    self.proc.terminate()
                    self.proc.wait(timeout=30)
                self.proc.stdout.close()
        self.step = "unmount"
        require(self.stats["mount_exit"] == 0 and not mounted(self.point), "unclean unmount")
        self.stats["success"] = True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("role", choices=("a", "b"))
    peer = Peer(parser.parse_args().role)
    try:
        peer.run()
    except (Exception, KeyboardInterrupt) as exc:  # noqa: BLE001 - report the failed test stage
        peer.stats["failed_step"] = peer.step
        detail = str(exc) if isinstance(exc, (RuntimeError, TimeoutError)) else type(exc).__name__
        print(f"peer {peer.role} failed at {peer.step}: {detail}", file=sys.stderr, flush=True)
    peer.stats["elapsed_s"] = round(time.monotonic() - peer.start, 3)
    print(json.dumps(peer.stats, separators=(",", ":")), flush=True)
    return 0 if peer.stats["success"] else 1


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    signal.signal(signal.SIGHUP, signal.default_int_handler)
    sys.exit(main())
