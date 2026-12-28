"""Opt-in kernel FUSE crash test with local generated files and a disposable store."""

import argparse
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time

BRIDGE = Path(__file__).resolve().parents[1] / "bridges/mount.py"


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def exercise(binary, legacy_reader=False):
    binary = Path(binary).resolve(strict=True)
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        source, store, mnt, spool = (root / p for p in ("src", "store", "mnt", "spool"))
        mnt.mkdir()
        source.mkdir()
        (source / "file").write_bytes(b"initial")
        (source / "unchanged").write_bytes(b"base bytes")
        env = dict(os.environ, DRIFT_STORE=str(store))
        env.pop("DRIFT_CACHE", None)
        cmd = [sys.executable, BRIDGE, "--bin", binary, "--store", store]

        def cli(*args):
            return subprocess.check_output([binary, *args], env=env, timeout=20)

        def rescue(status):
            result = subprocess.run(
                [*cmd, "recover", spool, "rescue"], capture_output=True, env=env, timeout=30
            )
            require(result.returncode == status, (result.returncode, result.stderr))
            return result

        base = cli("push", source).strip()
        cli("fork", base, "rescue")
        options = ["--legacy-reader"] if legacy_reader else []
        proc = subprocess.Popen([*cmd, "mount", "main", mnt, "--spool", spool, *options], env=env)
        try:
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline and proc.poll() is None and not os.path.ismount(mnt):
                time.sleep(0.05)
            require(os.path.ismount(mnt), "FUSE mount did not start")
            with (mnt / "file").open("r+b", buffering=0) as f:
                f.write(b"working")
                os.fsync(f.fileno())
            pending = spool / "pending.json"
            first = json.loads(pending.read_bytes())
            require((spool / first["dirty"]["file"]).read_bytes() == b"working", "missing fsync")
            require(b"in use" in rescue(1).stderr, "active spool accepted for recovery")
            target = mnt / "agent"
            target.mkdir()
            dest = target / "result"
            (mnt / "file").rename(dest)
            dest.chmod(0o751)
            (target / "new").write_bytes(b"created")
            (target / "alias").symlink_to("result")
            directory = os.open(target, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
            stable = pending.read_bytes()
            require("agent/result" in json.loads(stable)["dirty"], "directory fsync missed rename")

            # Change both data and names without acknowledging another checkpoint.
            with dest.open("r+b", buffering=0) as f:
                f.write(b"changed")
                f.truncate(2)
            dest.rename(mnt / "moved")
            (target / "new").unlink()
            (target / "alias").unlink()
            target.rmdir()
            (mnt / "scratch").write_bytes(b"unacknowledged")
            require(pending.read_bytes() == stable, "unrequested checkpoint")
            proc.kill()
            require(proc.wait(timeout=10) == -signal.SIGKILL, "mount did not die by SIGKILL")
        finally:
            # A disconnected FUSE mount cannot be stat'ed reliably after SIGKILL.
            subprocess.run(["fusermount3", "-uz", mnt], timeout=10, check=False)
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=10)

        require(cli("head", "main").strip() == base, "crash published remotely")
        require(cli("head", "rescue").strip() == base, "live recovery advanced rescue")
        data = spool / json.loads(stable)["dirty"]["agent/result"]
        require(data.read_bytes() == b"working", "unsynced overwrite reached checkpoint")
        data.write_bytes(b"damaged")
        require(b"checksum" in rescue(1).stderr, "same-size corruption went undetected")
        require(cli("head", "rescue").strip() == base, "bad checkpoint published")
        data.write_bytes(b"working")
        commit = rescue(0).stdout.strip()
        require(cli("head", "rescue").strip() == commit, "rescue did not advance")
        require(cli("cat", commit, "agent/result") == b"working", "wrong recovered data")
        require(cli("cat", commit, "agent/new") == b"created", "lost new inode")
        require(cli("cat", commit, "unchanged") == b"base bytes", "changed clean inode")
        index = json.loads(cli("index", commit))
        require(set(index) == {"", "agent", "agent/result", "agent/new", "agent/alias",
                               "unchanged"}, "wrong recovered namespace")
        require(index["agent/alias"]["target"] == "result", "wrong recovered symlink")
        require(index["agent/result"]["mode"] == 0o751, "wrong recovered mode")
        require(cli("cat", "main", "file") == b"initial", "main was overwritten")
        cli("verify", commit)
        cli("verify", base)
        print("SIGKILL recovery passed for file and directory fsync, names, modes and data.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary")
    parser.add_argument("--legacy-reader", action="store_true")
    args = parser.parse_args()
    exercise(args.binary, args.legacy_reader)
