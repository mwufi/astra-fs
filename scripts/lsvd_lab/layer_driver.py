"""Run one real foreground mount or one isolated reader on the disposable Linux guest."""

import argparse
import contextlib
import hashlib
import os
import sys
from pathlib import Path

import driver
from layer_workload import ENGINES
from volume import Volume
from workload import PAGE, SIZE


class SyncDisk(driver.Disk):
    """Map synchronous open flags and dirty close to real LSVD rbd_flush calls.

    The lab opens only one handle. The ordinary fsync path is unchanged.
    """

    def open(self, path, flags):
        self.synchronous = bool(flags & (os.O_SYNC | os.O_DSYNC))
        self.dirty = False
        return super().open(path, flags)

    def write(self, path, data, offset, fh, *, append=None):
        written = self.volume.write(offset, data)
        self.dirty = True
        if self.synchronous:
            self.fsync(path, 0, fh)
        return written

    def fsync(self, path, datasync, fh):
        self.volume.flush()
        self.dirty = False
        return 0

    def flush(self, path, fh):
        return self.fsync(path, 0, fh) if self.dirty else 0


class ExistingCache:
    """Supply the recovered on-disk cache to Volume without creating a fresh one."""

    def __init__(self, folder):
        self.folder = folder

    def mkdir(self, *, mode):
        if not self.folder.is_dir() or not list(self.folder.glob("*.wcache")):
            raise RuntimeError("missing original LSVD write cache")

    def __str__(self):
        return str(self.folder)


def verify(home, read):
    image = hashlib.sha256()
    for offset in range(0, SIZE, PAGE):
        body = read(offset, PAGE)
        if len(body) != PAGE:
            raise RuntimeError("short image")
        image.update(body)
    (home / "sha256").write_text(image.hexdigest())


def run(args):
    source, home = args.source, args.home
    sys.path[:0] = [str(source / "scripts"), str(source)]
    objects = home / "objects"
    if args.engine == "layer":
        from layer_client import Layer

        binary = source / "labs/layer/astra-layer"
        if args.action == "serve":
            import layer_mount

            return layer_mount.main(
                ["--root", str(objects), "--bin", str(binary), "--mountpoint", str(home / "mount")]
            )
        with Layer(binary, objects, readonly=True) as observer:
            if observer.size(1) != SIZE:
                raise RuntimeError("layer image size changed")
            verify(home, lambda offset, size: observer.read(1, offset, size))
        return 0

    import astra_mount

    if args.action == "verify":
        library = args.library if args.engine == "lsvd" else None
        driver.drive("verify", source, home, library)
    elif args.action == "recover-cache" and args.engine == "lsvd":
        with contextlib.closing(Volume(args.library, objects, ExistingCache(home / "cache"))) as disk:
            verify(home, disk.read)
    elif args.action != "serve":
        raise ValueError("invalid recovery action")
    elif args.engine == "lsvd":
        with contextlib.closing(Volume(args.library, objects, home / "cache")) as disk:
            astra_mount.serve(SyncDisk(disk), home / "mount")
    else:
        with driver.gateway(source, home) as fs:
            if fs.journal.db.execute("PRAGMA synchronous").fetchone()[0] != 2:
                raise ValueError("v1 journal requires SQLite FULL")
            if args.engine == "v1_publish":
                driver.serve_astra(fs, home)
            else:
                astra_mount.serve(astra_mount.Operations(fs), home / "mount")
    return 0


if __name__ == "__main__":
    os.umask(0o077)
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("action", choices=("serve", "verify", "recover-cache"))
    cli.add_argument("engine", choices=ENGINES)
    cli.add_argument("home", type=Path)
    cli.add_argument("source", type=Path)
    cli.add_argument("library", type=Path)
    raise SystemExit(run(cli.parse_args()))
