"""Opt-in Linux test. Uses a real kernel mount and only a temporary local store."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time


def smoke(binary):
    if not Path("/dev/fuse").is_char_device() or not shutil.which("fusermount3"):
        raise SystemExit("Requires FUSE 3, /dev/fuse and mount permissions")
    binary = Path(binary).resolve(strict=True)
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        store, src, mnt, spool = (root / p for p in ("store", "src", "mnt", "spool"))
        src.mkdir()
        mnt.mkdir()
        (src / "header.h").write_bytes(b"#define ANSWER 41\n")
        (src / "link").symlink_to("header.h")
        env = dict(os.environ, DRIFT_STORE=str(store), DRIFT_CACHE=str(root / "cache"))

        def cli(*args):
            return subprocess.check_output([binary, *args], env=env, timeout=30)

        base = cli("push", src).decode().strip()
        bridge = Path(__file__).resolve().parents[1] / "bridges/mount.py"
        p = subprocess.Popen(
            [
                sys.executable,
                bridge,
                "--bin",
                binary,
                "--store",
                store,
                "mount",
                "main",
                mnt,
                "--spool",
                spool,
            ],
            env=env,
        )
        try:
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline and p.poll() is None and not os.path.ismount(mnt):
                time.sleep(0.05)
            if not os.path.ismount(mnt):
                raise RuntimeError("mount failed to start")
            if (mnt / "link").read_bytes() != b"#define ANSWER 41\n":
                raise RuntimeError("bad pinned read")
            with (mnt / "edit").open("wb") as f:
                f.write(b"#define ANSWER 42\n")
                f.flush()
                os.fsync(f.fileno())
            (mnt / "edit").replace(mnt / "header.h")
            if (mnt / "link").read_bytes() != b"#define ANSWER 42\n":
                raise RuntimeError("bad updated read")
            if cli("head", "main").decode().strip() != base:
                raise RuntimeError("published before unmount")
            if shutil.which("cc"):
                subprocess.run(
                    ["cc", "-x", "c", "-", "-o", "app"],
                    cwd=mnt,
                    input=b'#include "header.h"\nint main(void){return ANSWER!=42;}\n',
                    check=True,
                    timeout=40,
                )
                subprocess.run([str(mnt / "app")], check=True, timeout=5)
            subprocess.run(["fusermount3", "-u", mnt], check=True, timeout=10)
            if p.wait(20):
                raise RuntimeError("mount failed during shutdown")
        finally:
            if os.path.ismount(mnt):
                subprocess.run(["fusermount3", "-uz", mnt], check=True, timeout=10)
            if p.poll() is None:
                p.kill()
                p.wait(5)
        if cli("cat", "main", "header.h") != b"#define ANSWER 42\n":
            raise RuntimeError("overlay not published")
        if cli("cat", base, "header.h") != b"#define ANSWER 41\n":
            raise RuntimeError("mutated old state")
        cli("verify", "main")
        print("Kernel mount and clean publication passed.")


if __name__ == "__main__":
    smoke(sys.argv[1])
