"""Fixed-length layer adapter tests.

DRIFT_TEST_FUSE=1 ASTRA_LAYER_BIN="$PWD/astra-layer" python3 -IB tests/test_layer_mount.py
Without a binary the kernel smoke test uses the in-memory fixture. Crash and
reopen checks always require the native writer and the real layer_client.
"""

import contextlib
import errno
import json
import os
from pathlib import Path
import random
import select
import signal
import stat
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import layer_mount as mount

BINARY = os.getenv("ASTRA_LAYER_BIN") or os.getenv("LAYER_BIN")


class Memory:
    """No persistence. Used only for adapter and kernel wiring checks."""

    def __init__(self, binary, root, readonly=False):
        self.data = {int(p.name): bytearray(p.read_bytes()) for p in (root / "base").iterdir()}
        self.syncs = 0

    def size(self, ident):
        return len(self.data[ident])

    def read(self, ident, offset, size):
        return bytes(self.data[ident][offset:offset + size])

    def write(self, ident, offset, data):
        self.data[ident][offset:offset + len(data)] = data
        return len(data)

    def sync(self):
        self.syncs += 1

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass


class LayerCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.base = self.root / "base"
        self.base.mkdir()
        rng = random.Random(729)
        self.original = {1: rng.randbytes((1 << 20) + 137), 2: rng.randbytes(4 * 4096 + 67)}
        for ident, data in self.original.items():
            (self.base / str(ident)).write_bytes(data)

    def error(self, code, fn, *args):
        with self.assertRaises(OSError) as caught:
            fn(*args)
        self.assertEqual(caught.exception.errno, code)


class Adapter(LayerCase):
    def connect(self, readonly=False):
        self.client = Memory(None, self.root)
        return mount.Operations(self.client, mount.register(self.root), readonly)

    def test_registration_and_fixed_length_contract(self):
        (self.base / "1000000").touch()
        ops = self.connect()
        self.assertEqual(ops.readdir("/", 0), [".", "..", "volume", "file-2", "file-1000000"])
        self.assertEqual(ops.getattr("/file-1000000")["st_size"], 0)
        for name in ("/file-1", "/file-02", "/file-3", "/../volume", "/base/1"):
            self.error(errno.ENOENT, ops.getattr, name)
        for flags in (os.O_TRUNC, os.O_APPEND):
            self.error(errno.EINVAL, ops.open, "/volume", os.O_WRONLY | flags)
        self.error(errno.EINVAL, ops.truncate, "/volume", 0)
        h = ops.open("/file-2", os.O_RDWR)
        end = len(self.original[2])
        self.error(errno.EFBIG, ops.write, None, b"ab", end - 1, h)
        self.error(errno.EINVAL, ops.write, None, b"x", -1, h)
        self.error(errno.EINVAL, ops.read, None, mount.MAX_IO + 1, 0, h)
        self.assertEqual(ops.read(None, 4096, end - 5, h), self.original[2][-5:])
        self.assertEqual(ops.read(None, 4096, end + 1, h), b"")
        ops.release(None, h)
        self.error(errno.EBADF, ops.read, None, 1, 0, h)
        self.assertEqual(self.client.data[2], self.original[2])

    def test_invalid_base_entries_and_disagreement_fail_closed(self):
        for name in ("01", "0", "1000001", "-1", "other"):
            path = self.base / name
            path.touch()
            self.error(errno.EINVAL, mount.register, self.root)
            path.unlink()
        (self.base / "3").symlink_to("1")
        self.error(errno.EINVAL, mount.register, self.root)
        (self.base / "3").unlink()
        client = Memory(None, self.root)
        client.data[2].clear()
        self.error(errno.EIO, mount.Operations, client, mount.register(self.root))

    def test_barrier_errors_retry_and_synchronous_handles(self):
        ops = self.connect()
        h = ops.open("/volume", os.O_WRONLY)
        r = ops.open("/volume", os.O_RDONLY)
        self.error(errno.EBADF, ops.read, None, 1, 0, h)
        self.error(errno.EBADF, ops.write, None, b"x", 0, r)
        ops.write(None, b"new", 8191, h)
        self.assertEqual(ops.read(None, 3, 8191, r), b"new")
        with patch.object(self.client, "sync", side_effect=OSError(errno.ENOSPC, "full")):
            self.error(errno.ENOSPC, ops.fsync, None, 0, h)
            self.error(errno.ENOSPC, ops.flush, None, h)
        ops.flush(None, h)
        ops.flush(None, h)
        self.assertEqual(self.client.syncs, 1)
        for flag in (os.O_SYNC, os.O_DSYNC):
            sync = ops.open("/file-2", os.O_WRONLY | flag)
            ops.write(None, b"ok", 0, sync)
            ops.release(None, sync)
        self.assertEqual(self.client.syncs, 3)
        with patch.object(self.client, "read", return_value=b""):
            self.error(errno.EIO, ops.read, None, 4, 0, r)
        with patch.object(self.client, "write", side_effect=BrokenPipeError()):
            self.error(errno.EIO, ops.write, None, b"a", 0, h)

    def test_observer_never_sends_mutations(self):
        ops = self.connect(readonly=True)
        h = ops.open("/volume", os.O_RDONLY)
        self.assertFalse(ops.getattr(None, h)["st_mode"] & 0o222)
        self.error(errno.EROFS, ops.open, "/volume", os.O_RDWR)
        self.error(errno.EROFS, ops.write, None, b"x", 0, h)
        self.error(errno.EROFS, ops.truncate, "/volume", 0)
        ops.fsync(None, 0, h)
        ops.release(None, h)
        self.assertEqual(self.client.syncs, 0)


@unittest.skipUnless(os.getenv("DRIFT_TEST_FUSE") == "1", "requires Linux FUSE 3")
class Kernel(LayerCase):
    @contextlib.contextmanager
    def mounted(self, readonly=False, crash=False):
        # Keep the mount outside the store. Never recursively remove a mount.
        point = Path(tempfile.mkdtemp(prefix="layer drive ")).resolve()
        launcher = [ROOT / "scripts/layer_mount.py"] if BINARY else [__file__, "--fixture"]
        command = [sys.executable, "-IB", *launcher, "--bin", BINARY or sys.executable,
                   "--root", self.root, "--mountpoint", point]
        if readonly:
            command.append("--read-only")
        proc = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                stdin=subprocess.DEVNULL, start_new_session=True)
        try:
            self.assertTrue(select.select([proc.stdout], [], [], 30)[0], "mount timed out")
            line = proc.stdout.readline()
            if not line:
                self.fail(f"mount failed: {proc.stderr.read()!r}")
            self.assertEqual(json.loads(line)["writable"], not readonly)
            self.assertTrue(mount.mounted(point))
            yield point, proc
        finally:
            try:
                if mount.mounted(point):
                    subprocess.run(["fusermount3", "-u", point], check=True, timeout=15)
                _, errors = proc.communicate(timeout=20)
                self.assertEqual(proc.returncode, -signal.SIGKILL if crash else 0, errors)
            finally:
                if proc.poll() is None:
                    os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait(timeout=10)
                if not mount.mounted(point):
                    point.rmdir()

    def compare(self, point, expected):
        for ident, name in ((1, "volume"), (2, "file-2")):
            data = (point / name).read_bytes()
            self.assertEqual(len(data), len(expected[ident]))
            if data != expected[ident]:
                first = next(i for i, b in enumerate(data) if b != expected[ident][i])
                self.fail(f"wrong {name} byte at {first}")

    def test_kernel_io_bounds_and_close(self):
        with self.mounted() as (point, _):
            self.assertEqual(set(os.listdir(point)), {"volume", "file-2"})
            path = point / "volume"
            flags = os.statvfs(point).f_flag
            for flag in (os.ST_NOSUID, os.ST_NODEV, os.ST_NOEXEC):
                self.assertTrue(flags & flag)
            self.assertTrue(stat.S_ISREG(path.stat().st_mode))
            end = len(self.original[1])
            with path.open("r+b", buffering=0) as writer, path.open("rb", buffering=0) as reader:
                os.pwrite(writer.fileno(), b"edit", 4094)
                self.assertEqual(os.pread(reader.fileno(), 4, 4094), b"edit")
                self.error(errno.EFBIG, os.pwrite, writer.fileno(), b"no", end - 1)
                self.assertEqual(os.pread(reader.fileno(), 8, end - 2), self.original[1][-2:])
                self.error(errno.EINVAL, os.ftruncate, writer.fileno(), end - 1)
            self.error(errno.EINVAL, os.open, path, os.O_WRONLY | os.O_TRUNC)
            self.assertEqual(path.stat().st_size, end)
            self.assertEqual(path.read_bytes()[4094:4098], b"edit")
        self.assertEqual((self.base / "1").read_bytes(), self.original[1])

    def test_kernel_read_only(self):
        with self.mounted(readonly=True) as (point, _):
            self.assertTrue(os.statvfs(point).f_flag & os.ST_RDONLY)
            self.compare(point, self.original)
            self.error(errno.EROFS, os.open, point / "volume", os.O_RDWR)

    @unittest.skipUnless(BINARY, "requires the native layer binary")
    def test_native_barriers_visible_to_fresh_observers(self):
        expected = {k: bytearray(v) for k, v in self.original.items()}
        with self.mounted() as (point, _):
            for block, flag in enumerate((os.O_DSYNC, os.O_SYNC, 0, 0)):
                data = bytes([block + 1]) * 4096
                offset = block * 4096
                fd = os.open(point / "volume", os.O_WRONLY | flag)
                try:
                    self.assertEqual(os.pwrite(fd, data, offset), len(data))
                    expected[1][offset:offset + len(data)] = data
                    if block == 2:
                        os.fdatasync(fd)
                    if block == 3:
                        os.close(fd)
                        fd = None
                    with self.mounted(readonly=True) as (observer, _):
                        self.compare(observer, expected)
                finally:
                    if fd is not None:
                        os.close(fd)

    @unittest.skipUnless(BINARY, "requires the native layer binary")
    def test_native_global_sync_kill_and_cold_reopen(self):
        expected = {k: bytearray(v) for k, v in self.original.items()}
        with self.mounted(crash=True) as (point, proc):
            fds = {}
            try:
                for ident, name in ((1, "volume"), (2, "file-2")):
                    fds[ident] = os.open(point / name, os.O_RDWR)
                for ident, offset, data in [
                    (1, 4096, b"A" * 4096), (2, 8191, b"second"),
                    (1, 4094, b"overlap"), (1, len(expected[1]) - 4, b"tail"),
                    (2, 8192, b"EDIT"),
                ]:
                    self.assertEqual(os.pwrite(fds[ident], data, offset), len(data))
                    expected[ident][offset:offset + len(data)] = data
                self.compare(point, expected)
                # Only inode 1 receives a barrier. Both writer fds remain open.
                os.fsync(fds[1])
                with self.mounted(readonly=True) as (observer, _):
                    self.compare(observer, expected)
                    self.error(errno.EROFS, os.open, observer / "volume", os.O_RDWR)
                # The mount and native child share this test-only process group.
                os.killpg(proc.pid, signal.SIGKILL)
                self.assertEqual(proc.wait(timeout=10), -signal.SIGKILL)
            finally:
                for fd in fds.values():
                    with contextlib.suppress(OSError):
                        os.close(fd)
        with self.mounted(readonly=True) as (cold, _):
            self.compare(cold, expected)
        with self.mounted() as (writer, _):
            self.compare(writer, expected)
        for ident, data in self.original.items():
            self.assertEqual((self.base / str(ident)).read_bytes(), data)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--fixture"]:
        sys.modules["layer_client"] = types.SimpleNamespace(Layer=Memory)
        sys.exit(mount.main(sys.argv[2:]))
    unittest.main()
