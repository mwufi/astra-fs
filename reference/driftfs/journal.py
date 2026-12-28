"""Durable local snapshots for the single-threaded writable overlay.

pending.json remains the v1 seal input. Its replacement is the only visibility
boundary. A checksum marker and all immutable inodes it names must reach disk
before that replacement. No recovery operation scans for a "latest" generation.
"""

import errno
import fcntl
import hashlib
import json
import os
import re
import stat
from contextlib import contextmanager
from pathlib import Path

MAX_MANIFEST = 512 << 20  # Same limit as the Blood seal reader.


def local_file(path, mode):
    def opener(name, flags):
        fd = os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            os.close(fd)
            raise OSError(errno.EIO, "expected a private regular spool file", name)
        return fd

    return open(path, mode, opener=opener)


def _sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def copy_prefix(source, target, length):
    """Copy locally in kernel when possible. The caller streams any remainder."""
    if not length or not hasattr(os, "copy_file_range"):
        return 0
    copied = 0
    with local_file(source, "rb") as stream:
        while copied < length:
            try:
                n = os.copy_file_range(stream.fileno(), target.fileno(), min(length - copied, 8 << 20))
            except OSError as exc:
                if exc.errno not in (errno.EXDEV, errno.EINVAL, errno.ENOSYS, errno.EOPNOTSUPP):
                    raise
                break
            if not n:
                break
            copied += n
    if copied:
        target.seek(copied)
    return copied


@contextmanager
def exclusive(spool):
    """Do not race a mount, cleanup or another recovery of this spool."""
    fd = os.open(spool, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ValueError("expected a private spool owned by this user")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise OSError(errno.EBUSY, "spool is in use", spool) from exc
        yield
    finally:
        os.close(fd)


def _inode_hash(path, size, *, sync=False):
    with local_file(path, "rb") as stream:
        if os.fstat(stream.fileno()).st_size != size:
            raise OSError(errno.EIO, "incorrect spool inode size", path)
        if sync:
            os.fsync(stream.fileno())
        digest = hashlib.sha256()
        while block := stream.read(1 << 20):
            digest.update(block)
        return digest.digest()


def _receipt(spool, raw, hashes):
    # The manifest binds every name to its inode. Fixed-size file hashes follow
    # in inode filename order. An empty marker avoids a second mutable pointer.
    digest = hashlib.sha256(raw)
    for path in sorted(hashes):
        digest.update(hashes[path])
    return spool / "checks-v1" / digest.hexdigest()


@contextmanager
def recovery(spool: Path):
    """Lock through publication. Legacy spools have no checksum directory."""
    with exclusive(spool):
        with local_file(spool / "pending.json", "rb") as manifest:
            if os.fstat(manifest.fileno()).st_size > MAX_MANIFEST:
                raise ValueError("pending manifest too large")
            raw = manifest.read()
        pending = json.loads(raw)
        if not isinstance(pending, dict) or pending.keys() != {"base", "entries", "dirty"}:
            raise ValueError("invalid pending manifest")
        entries, files = pending["entries"], pending["dirty"]
        if not isinstance(entries, dict) or not isinstance(files, dict):
            raise ValueError("invalid pending index")
        hashes = {}
        dirty = {}
        for name, inode in files.items():
            if not isinstance(inode, str) or not re.fullmatch("inode-[1-9][0-9]*", inode):
                raise ValueError("invalid dirty inode")
            path = spool / inode
            entry = entries.get(name)
            if path in hashes or not isinstance(entry, dict) or entry.get("kind") != "file":
                raise ValueError("invalid dirty file")
            hashes[path] = _inode_hash(path, entry.get("size"))
            dirty[name] = path
        receipt = _receipt(spool, raw, hashes)
        try:
            info = receipt.parent.lstat()
        except FileNotFoundError:
            pass  # v1 spools written before checksummed checkpoints.
        else:
            if not stat.S_ISDIR(info.st_mode):
                raise ValueError("invalid checkpoint directory")
            try:
                with local_file(receipt, "rb") as marker:
                    if marker.read(1):
                        raise ValueError("invalid checkpoint marker")
            except FileNotFoundError as exc:
                raise ValueError("checkpoint checksum mismatch") from exc
        yield pending["base"], entries, dirty


class Checkpoints:
    def __init__(self, spool):
        self.spool = spool
        self.frozen = {}
        self.receipts = set()
        self.checks_created = False
        spool.mkdir(mode=0o700, exist_ok=False)
        _sync_dir(spool.parent)

    def save(self, base, entries, dirty, opened, *, final=False):
        pending = dict(base=base, entries=entries, dirty={k: v.name for k, v in dirty.items()})
        raw = json.dumps(pending, separators=(",", ":"), allow_nan=False).encode("ascii")
        if len(raw) > MAX_MANIFEST:
            raise OSError(errno.EFBIG, "pending manifest too large")
        hashes = {}
        for name, path in dirty.items():
            if path in self.frozen:
                hashes[path] = self.frozen[path]
                if final and _inode_hash(path, entries[name]["size"]) != hashes[path]:
                    raise OSError(errno.EIO, "checkpoint checksum mismatch", path)
            else:
                hashes[path] = _inode_hash(path, entries[name]["size"], sync=True)
        receipt = _receipt(self.spool, raw, hashes)
        if not self.checks_created:
            receipt.parent.mkdir(mode=0o700)
            self.checks_created = True
        if receipt not in self.receipts:
            marker = local_file(receipt, "xb")
            try:
                with marker:
                    os.fsync(marker.fileno())
            except BaseException:
                receipt.unlink(missing_ok=True)
                raise
            self.receipts.add(receipt)
        _sync_dir(receipt.parent)
        tmp = self.spool / "pending.tmp"
        stream = local_file(tmp, "xb")
        try:
            with stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            # Commit inode directory entries before publishing the manifest.
            _sync_dir(self.spool)
            # If the rename or its fsync reports an error, either manifest
            # could survive a crash. Keep both generations immutable on retry.
            self.frozen.update(hashes)
            os.replace(tmp, self.spool / "pending.json")
            _sync_dir(self.spool)
        finally:
            tmp.unlink(missing_ok=True)

        # Open, unlinked files can still serve reads through existing handles.
        for obsolete in self.frozen.keys() - hashes.keys() - opened:
            obsolete.unlink(missing_ok=True)
        for old in self.receipts - {receipt}:
            old.unlink(missing_ok=True)
        self.frozen = hashes
        self.receipts = {receipt}

    def published(self):
        # Remove the recovery pointer first, only after remote publication.
        (self.spool / "pending.json").unlink()
        _sync_dir(self.spool)
        for path in self.frozen.keys() | self.receipts:
            path.unlink(missing_ok=True)
        for directory in (self.spool / "checks-v1", self.spool):
            try:
                directory.rmdir()
            except OSError as exc:
                if exc.errno != errno.ENOTEMPTY:
                    raise
