"""Isolated process for seeding, serving or verifying one engine's object directory."""

import argparse
import contextlib
import errno
import io
import json
import os
import stat
import subprocess
import sys
import threading
from pathlib import Path
from time import perf_counter_ns as clock
from types import SimpleNamespace

from workload import PAGE, SIZE, digest, initial
from volume import Volume


@contextlib.contextmanager
def gateway(source, home):
    import astra_auth
    import astra_gateway
    import astra_mount

    auth = ["--auth-file", str(home / "users.json"), "--output-dir", str(home / "keys")]
    with contextlib.redirect_stdout(io.StringIO()):
        if astra_auth.main(["init", *auth]) or astra_auth.main([
            "add", "--name", "writer", "--branch", "main", *auth
        ]):
            raise RuntimeError("fixture credentials failed")
    opts = astra_gateway.options([
        "--bin", str(source / "drift"), "--port", "0", "--store", str(home / "objects"),
        "--state", str(home / "state"), "--auth-file", str(home / "users.json"),
    ])
    with astra_gateway.serve(opts) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}"
            with contextlib.closing(astra_mount.astra.Gateway(url, home / "keys/writer.token")) as api:
                with contextlib.closing(astra_mount.FileSystem(api, "main", home / "cache")) as fs:
                    yield fs
        finally:
            server.shutdown()
            thread.join(5)


class Disk:
    """Expose one fixed-size image to the same single-threaded libfuse adapter."""

    use_ns = flag_nopath = flag_nullpath_ok = True
    fs = SimpleNamespace(writable=True)

    def __init__(self, volume):
        self.volume = volume

    def init(self, path):
        pass

    def getattr(self, path, fh=None):
        directory = path == "/"
        if not directory and path != "/volume" and fh != 1:
            raise FileNotFoundError(errno.ENOENT, "missing volume")
        return {
            "st_ino": 1 if directory else 2, "st_nlink": 2 if directory else 1,
            "st_mode": stat.S_IFDIR | 0o700 if directory else stat.S_IFREG | 0o600,
            "st_size": 0 if directory else SIZE, "st_uid": os.getuid(), "st_gid": os.getgid(),
            "st_blksize": PAGE, "st_blocks": 0 if directory else SIZE // 512, "st_mtime": 0,
        }

    def open(self, path, flags):
        if path != "/volume":
            raise FileNotFoundError(errno.ENOENT, "missing volume")
        return 1

    def release(self, path, fh):
        return 0

    def read(self, path, size, offset, fh):
        return self.volume.read(offset, size)

    def write(self, path, data, offset, fh, *, append=None):
        return self.volume.write(offset, data)

    def fsync(self, path, datasync, fh):
        self.volume.flush()
        return 0


def serve_astra(fs, home):
    import astra_mount

    class Batch(astra_mount.Operations):
        # Keep the actual read/write and local fsync paths. Add publication to
        # each lab barrier to measure the complete cost of flushing one batch.
        before = None

        def write(self, *args, **kwargs):
            if self.before is None:
                self.before = fs.pages.received + fs.upload_pages.received
            return super().write(*args, **kwargs)

        def fsync(self, path, datasync, fh):
            after_ack = fs.pages.received + fs.upload_pages.received
            start = clock()
            super().fsync(path, datasync, fh)
            local = clock()
            after_local = fs.pages.received + fs.upload_pages.received
            if self.before is None or not fs.synchronize(force=True):
                raise OSError(errno.EIO, "no pending writes at barrier")
            published = clock()
            state = fs.status()
            if state["pending"] or state["conflicts"]:
                raise OSError(errno.EIO, "publication failed")
            received.append({
                "local_fsync_ns": local - start,
                "publisher_ns": published - local,
                "write_received_bytes": after_ack - self.before,
                "drain_received_bytes": after_local - after_ack,
                "publish_received_bytes": state["received"] - after_local,
            })
            self.before = None
            return 0

    received = []
    astra_mount.serve(Batch(fs), home / "mount")
    (home / "received.json").write_text(json.dumps(received))


def drive(action, source, home, library):
    sys.path[:0] = [str(source / "scripts"), str(source)]
    import astra_mount

    objects = home / "objects"
    if action == "seed":
        data = initial()
        if library:
            objects.mkdir()
            with contextlib.closing(Volume(library, objects, home / "cache", size=SIZE)) as disk:
                for i in range(0, SIZE, PAGE):
                    disk.write(i, data[i:i + PAGE])
                disk.flush()
        else:
            folder = home / "seed"
            folder.mkdir()
            (folder / "volume").write_bytes(data)
            subprocess.run([source / "drift", "push", folder], check=True, env={
                **os.environ, "DRIFT_STORE": str(objects), "DRIFT_CACHE": str(home / "cache")
            })
        return

    with contextlib.ExitStack() as stack:
        if library:
            volume = stack.enter_context(contextlib.closing(Volume(library, objects, home / "cache")))
            if action == "serve":
                return astra_mount.serve(Disk(volume), home / "mount")
            read = volume.read
        else:
            fs = stack.enter_context(gateway(source, home))
            if action == "serve":
                return serve_astra(fs, home)
            ino = fs.lookup(1, "volume")
            if fs.getattr(ino)["size"] != SIZE:
                raise ValueError("unexpected size after publication")

            def read(offset, size):
                return fs.read(ino, offset, size)

        # Always consume the full object directory from an independent process
        # with empty caches. Never use the writer's journal or its gateway.
        data = b"".join(read(i, PAGE) for i in range(0, SIZE, PAGE))
        if len(data) != SIZE:
            raise ValueError("short image")
        (home / "sha256").write_text(digest(data))


if __name__ == "__main__":
    os.umask(0o077)
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("action", choices=["seed", "serve", "verify"])
    cli.add_argument("source", type=Path)
    cli.add_argument("home", type=Path)
    cli.add_argument("--lsvd", type=Path)
    args = cli.parse_args()
    drive(args.action, args.source, args.home, args.lsvd)
