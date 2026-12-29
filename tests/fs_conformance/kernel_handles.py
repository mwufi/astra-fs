"""Opt in with --mount to check retained descriptors on an isolated macOS NFS volume."""

from __future__ import annotations

import argparse
import io
import json
import os
import select
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from backends import check, pair
from cases import put, snapshot

ORIGINAL = bytes(range(256)) * 1025 + b"end"
NEW = b"replacement"


def edit(root, action, *, pause=False):
    """Run in the client process. Never look up the old file's temporary name."""
    doc = root / "document"
    with doc.open("r+b", buffering=0) as original:
        fd = original.fileno()
        old = os.fstat(fd).st_ino
        if action == "open-unlink":
            doc.unlink()
            check(not doc.exists(), "unlinked name is still visible")
            doc.write_bytes(NEW)
        else:
            (root / "draft").replace(doc)
        check(doc.stat().st_ino != old, "new document aliases retained inode")
        check(os.fstat(fd).st_ino == old, "open descriptor changed inode")
        check(os.fstat(fd).st_nlink == 0, "retained descriptor still reports a link")
        check(doc.stat().st_nlink == 1, "replacement has wrong link count")
        check(doc.read_bytes() == NEW, "replacement missing")
        check(os.pread(fd, 32, len(ORIGINAL) - 32) == ORIGINAL[-32:], "lost retained tail")
        check(os.pwrite(fd, b"past", 0) == 4, "short retained write")
        os.ftruncate(fd, 4)
        os.fsync(fd)
        modified = os.fstat(fd).st_mtime_ns
        named = doc.stat()
        os.fchmod(fd, 0o400)
        current = os.fstat(fd)
        check(current.st_mode & 0o777 == 0o400, "fchmod missed retained inode")
        check(current.st_mtime_ns == modified, "fchmod changed retained mtime")
        check(doc.stat().st_mode == named.st_mode, "fchmod changed replacement mode")
        check(os.pread(fd, 32, 0) == b"past", "old descriptor lost its edits")
        check(doc.read_bytes() == NEW, "old descriptor modified the new file")
        if pause:
            print("held", flush=True)
            check(sys.stdin.readline() == "close\n", "missing publication handshake")
            check(os.pread(fd, 32, 0) == b"past", "publication changed the old file")
    check(doc.read_bytes() == NEW, "close corrupted the replacement")
    check(not any(name.startswith(".nfs") for name in os.listdir(root)), "left a kernel rename")


@contextmanager
def mounted(drive):
    import nfs

    # Outside every automatically cleaned tree. Never recurse into a mountpoint.
    private = Path(tempfile.mkdtemp(prefix="astra-handles-", dir="/private/tmp"))
    point = private / "Astra FS"
    point.mkdir(mode=0o700)
    volume = nfs.Volume(drive.fs, writable=True, browse=False)
    try:
        volume.mount(point)
        check(volume.mounted(), "private native mount missing")
        yield point
    finally:
        volume.close()
        check(nfs._mountinfo(point) is None, "normal eject did not complete")
        point.rmdir()
        private.rmdir()


def held_publication(drive, point, action):
    # Keep the NFS server responsive while the separate client holds its fd.
    program = (
        "import sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); "
        "from kernel_handles import edit; edit(Path(sys.argv[2]), sys.argv[3], pause=True)"
    )
    cmd = [sys.executable, "-IB", "-c", program, str(HERE), str(point), action]
    env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": str(drive.home), "TMPDIR": str(drive.home)}
    with subprocess.Popen(cmd, cwd=drive.home, env=env, stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, text=True) as client:
        try:
            check(select.select([client.stdout], [], [], 30)[0], "descriptor test timed out")
            check(client.stdout.readline() == "held\n", "client failed before publication")
            fs = drive.fs
            status = fs.status()
            check(status["retained"] == 1, "missing local kernel rename")
            for _ in range(status["pending"] - status["retained"]):
                check(fs.synchronize(force=True), "pending edit did not publish")
            check(not fs.synchronize(force=True), "published a retained inode")
            drive.check_queue(1)
            held = fs.api.tree("main")
            current = io.BytesIO()
            fs.api.read(held["commit"], "document", current, len(NEW))
            check(current.getvalue() == NEW, "wrong published bytes")
            client.communicate("close\n", timeout=30)
            check(client.returncode == 0, f"client exited {client.returncode}")
            return held
        finally:
            if client.poll() is None:
                # Release the waiting test client on assertion failure. The
                # server stays live through normal eject, even on a timeout.
                try:
                    client.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    client.kill()
                    client.wait(timeout=5)


def run(action, binary):
    with pair(None, binary=binary) as (oracle, drive):
        for fs in (oracle, drive):
            put(fs, "document", ORIGINAL)
            if action == "open-replace":
                put(fs, "draft", NEW)
        edit(oracle.root, action)
        drive.restart(publish=True)
        with mounted(drive) as point:
            held = held_publication(drive, point, action)
        drive.restart(publish=True)
        check(snapshot(drive) == snapshot(oracle), "different cold tree after last close")
        check([e["path"] for e in drive.fs.api.tree("main")["entries"]] == ["document"],
              "unexpected entry published after close")
        # Check all revisions, including the rename before the retained write.
        check(drive.fs.status()["retained"] == 0, "retained inode leaked after close")
        check([e["path"] for e in held["entries"]] == ["document"], "published a kernel rename")
        history = drive.fs.api.json("log?ref=main&limit=64")["commits"]
        check(not history[-1]["parents"], "history check did not reach the initial commit")
        for commit in history:
            for row in drive.fs.api.tree(commit["id"])["entries"]:
                check(row["path"] in ("document", "draft"), "temporary name entered history")
                check(row["size"] in (len(ORIGINAL), len(NEW)), "retained bytes entered history")
                data = io.BytesIO()
                drive.fs.api.read(commit["id"], row["path"], data, row["size"])
                check(data.getvalue() in (ORIGINAL, NEW), "unexpected historical content")
        print(json.dumps({
            "case": action, "status": "PASS", "checked_commits": len(history),
            "published_nfs_names": 0, "retained_edit_in_history": False,
        }), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mount", action="store_true", required=True)
    parser.add_argument("--bin", type=Path, help="trusted native Blood executable")
    args = parser.parse_args()
    if sys.platform != "darwin" or os.geteuid() == 0:
        parser.error("requires a regular macOS user account")
    os.umask(0o077)
    for name in ("open-unlink", "open-replace"):
        run(name, args.bin.resolve(strict=True) if args.bin else None)
