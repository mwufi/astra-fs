"""NFS protocol tests. Pass --mount to exercise the native macOS kernel client."""

import errno
import fcntl
import itertools
import os
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import nfs
from nfs import _XDR, _opaque, _q, _u

LIVE = "--mount" in sys.argv and sys.platform == "darwin"
if "--mount" in sys.argv:
    sys.argv.remove("--mount")

SIZE = 2 << 30
MOVIE = "render.mp4"


class MemoryFS:
    """A synthetic 2 GiB file and small scratch files. No gateway or credentials."""

    def __init__(self):
        self.ids = itertools.count(3)
        self.children = {1: {MOVIE: 2}}
        self.parents = {1: 1, 2: 1}
        self.attrs = {
            1: {"kind": "dir", "size": 4096, "mode": 0o755, "mtime": time.time_ns()},
            2: {"kind": "file", "size": SIZE, "mode": 0o644, "mtime": time.time_ns()},
        }
        self.reads, self.writes, self.commits = [], [], []

    def getattr(self, ino):
        if ino not in self.attrs:
            raise OSError(errno.ESTALE, "Stale")
        return self.attrs[ino]

    def lookup(self, ino, name):
        if name == ".":
            return ino
        if name == "..":
            return self.parents[ino]
        if name not in self.children[ino]:
            raise FileNotFoundError(errno.ENOENT, "Missing")
        return self.children[ino][name]

    def readdir(self, ino):
        return list(self.children[ino].items())

    def create(self, parent, name, mode, *, directory, exclusive):
        if name in self.children[parent]:
            if exclusive or directory:
                raise FileExistsError(errno.EEXIST, "Exists")
            return self.children[parent][name]
        ino = next(self.ids)
        self.children[parent][name] = ino
        self.parents[ino] = parent
        self.attrs[ino] = {
            "kind": "dir" if directory else "file",
            "size": 0,
            "mode": mode,
            "mtime": time.time_ns(),
        }
        if directory:
            self.children[ino] = {}
        self.attrs[parent]["mtime"] = time.time_ns()
        return ino

    def readlink(self, ino):
        raise OSError(errno.EINVAL, "Not a link")

    def rename(self, parent, name, to_parent, to_name):
        ino = self.children[parent].pop(name)
        self.children[to_parent][to_name] = ino
        self.attrs[parent]["mtime"] = self.attrs[to_parent]["mtime"] = time.time_ns()
        self.parents[ino] = to_parent

    def remove(self, parent, name, *, directory):
        ino = self.lookup(parent, name)
        if directory and self.children[ino]:
            raise OSError(errno.ENOTEMPTY, "Not empty")
        del self.children[parent][name], self.attrs[ino]
        self.attrs[parent]["mtime"] = time.time_ns()

    def setattr(self, ino, *, size=None, mode=None, mtime=None):
        attr = self.getattr(ino)
        if mode is not None:
            attr["mode"] = mode
        if size is not None:
            attr["size"] = size
        attr["mtime"] = mtime or time.time_ns()

    @staticmethod
    def pattern(pos, count):
        off = pos % 251
        return (bytes(range(251)) * (count // 251 + 2))[off : off + count]

    def read(self, ino, offset, size):
        length = max(0, min(size, self.attrs[ino]["size"] - offset))
        self.reads.append((ino, offset, length))
        data = bytearray(self.pattern(offset, length) if ino == 2 else bytes(length))
        for item, at, payload in self.writes:
            start = max(offset, at)
            end = min(offset + length, at + len(payload))
            if item == ino and start < end:
                data[start - offset : end - offset] = payload[start - at : end - at]
        return bytes(data)

    def write(self, ino, offset, data):
        self.writes.append((ino, offset, data))
        self.setattr(ino, size=max(self.attrs[ino]["size"], offset + len(data)))
        return len(data)

    def fsync(self, ino):
        self.commits.append(ino)


class ProtocolTests(unittest.TestCase):
    def setUp(self):
        self.fs = MemoryFS()
        self.protocol = nfs._Protocol(self.fs, True, Path(__file__).parent)
        self.ids = itertools.count(1)
        self.root = _opaque(self.protocol.handle(1))
        self.file = _opaque(self.protocol.handle(2))

    def rpc(self, proc, body, *, program=nfs._NFS, uid=None, xid=None):
        ident = next(self.ids) if xid is None else xid
        creds = _u(0) + _opaque(b"local") + _u(os.getuid() if uid is None else uid, os.getgid(), 0)
        header = _u(ident, 0, 2, program, 3, proc, 1) + _opaque(creds) + _u(0, 0)
        reply = self.protocol.request(header + body)
        self.assertEqual(reply[:8], _u(ident, 1))
        return reply[8:]

    def call(self, proc, body, *, status=0, **kwargs):
        result = self.rpc(proc, body, **kwargs)
        self.assertEqual(result[:16], _u(0, 0, 0, 0))
        self.assertEqual(result[16:20], _u(status))
        return result[20:]

    def test_single_mount_user_and_handle_scope(self):
        share = _opaque(self.protocol.share.encode())
        self.assertEqual(self.rpc(1, share, program=nfs._MOUNT, uid=os.getuid() + 1), _u(1, 1, 5))
        self.call(1, _opaque(b"/wrong"), program=nfs._MOUNT, status=13)
        self.assertEqual(self.call(1, share, program=nfs._MOUNT), self.root + _u(1, 1))
        self.call(1, share, program=nfs._MOUNT, status=13)
        other = nfs._Protocol(self.fs, True, Path(__file__).parent)
        self.call(1, _opaque(other.handle(1)), status=70)
        self.call(1, _opaque(b"invalid"), status=10001)
        self.assertEqual(self.call(1, self.root)[:8], _u(2, 0o700))
        self.assertEqual(self.call(1, self.file)[:8], _u(1, 0o600))

    def test_read_only_and_missing_permissions(self):
        self.fs.attrs[2]["mode"] = 0o400
        self.assertEqual(self.call(4, self.file + _u(63))[-4:], _u(1))
        self.protocol.writable = False
        self.assertEqual(self.call(4, self.root + _u(63))[-4:], _u(3))
        self.assertEqual(self.call(1, self.root)[:8], _u(2, 0o500))
        for proc in nfs._MUTATIONS:
            self.call(proc, self.root, status=30)
        self.assertFalse(self.fs.writes)

    def test_stable_write_commit_and_duplicate_delivery(self):
        body = self.file + _q(47) + _u(3, 0) + _opaque(b"new")
        result = self.call(7, body, xid=500)
        self.assertEqual(result[-16:], _u(3, 2) + self.protocol.verifier)
        self.assertEqual(self.call(7, body, xid=500), result)
        self.assertEqual(self.fs.writes, [(2, 47, b"new")])
        self.assertEqual(self.call(21, self.file + _q(0) + _u(0))[-8:], self.protocol.verifier)
        self.assertEqual(self.fs.commits, [2])
        with patch.object(self.fs, "write", side_effect=OSError(errno.ENOSPC, "Private detail")):
            self.assertEqual(self.call(7, body, status=28), _u(0, 0))

    def test_malformed_requests_never_apply(self):
        valid = self.file + _q(0) + _u(1, 2) + _opaque(b"a")
        for malformed in (
            valid[:-1],
            valid + _u(1),
            valid[:-1] + b"\x01",
            self.file + _q(0) + _u(1, 4) + _opaque(b"a"),
            self.file + _q(0) + _u(1, 2, nfs._WRITE + 1),
        ):
            self.assertEqual(self.rpc(7, malformed), _u(0, 0, 0, 4))
        self.call(7, self.file + _q(0) + _u(2, 2) + _opaque(b"a"), status=22)
        self.call(7, self.file + _q(nfs._MAX_SIZE) + _u(1, 2) + _opaque(b"a"), status=27)
        for name in (b"\xff", b"", b"../file", b".", b"..", b"a\x00b"):
            self.call(12, self.root + _opaque(name), status=22)
        self.call(12, self.root + _opaque(b"x" * 256), status=63)
        self.call(5, self.file, status=22)
        self.assertEqual(self.rpc(10, self.file), _u(0, 0, 0, 4))
        for proc in (11, 15):
            self.call(proc, self.file, status=10004)
        self.assertFalse(self.fs.writes)
        self.assertEqual(self.fs.readdir(1), [(MOVIE, 2)])

    def test_guarded_setattr(self):
        untouched = dict(self.fs.attrs[2])
        self.call(2, self.file + _u(0, 1, os.geteuid(), 0, 0, 1, 0, 0))
        self.assertEqual(self.fs.attrs[2], untouched)
        args = self.file + _u(0, 0, 0, 1) + _q(777) + _u(0, 0, 1)
        self.call(2, args + _q(0), status=10002)
        self.assertEqual(self.fs.attrs[2]["size"], SIZE)
        self.call(2, args + nfs._time(self.fs.attrs[2]["mtime"]))
        self.assertEqual(self.fs.attrs[2]["size"], 777)
        self.call(2, self.file + _u(0, 1, os.getuid() + 1), status=1)

    def test_read_limit_and_eof(self):
        req = self.file + _q(SIZE // 2) + _u(0xFFFFFFFF)
        data = self.call(6, req)
        self.assertEqual(data[88:96], _u(nfs._READ, 0))
        self.assertEqual(self.fs.reads, [(2, SIZE // 2, nfs._READ)])
        self.assertEqual(self.call(6, self.file + _q(SIZE - 2) + _u(5))[88:96], _u(2, 1))

    def test_staging_capacity_and_transfer_sizes(self):
        disk = os.statvfs(self.protocol.staging)
        with patch.object(os, "statvfs", return_value=disk) as statvfs:
            space = self.call(18, self.root)
        statvfs.assert_called_once_with(self.protocol.staging)
        self.assertEqual(space[88:96], _q(disk.f_blocks * disk.f_frsize))
        self.assertEqual(space[104:112], _q(disk.f_bavail * disk.f_frsize))
        info = self.call(19, self.root)
        self.assertEqual(info[88:104], _u(nfs._READ, nfs._READ, 4096, nfs._WRITE))

    def test_overquota_stat_and_stale_mount_queries(self):
        disk = SimpleNamespace(
            f_blocks=10,
            f_bfree=11,
            f_bavail=-1,
            f_bsize=4096,
            f_frsize=0,
            f_files=100,
            f_ffree=20,
            f_favail=30,
        )
        with patch.object(os, "statvfs", return_value=disk):
            space = self.call(18, self.root)
        self.assertEqual(space[88:], _q(40960, 40960, 0, 100, 20, 20) + _u(0))
        del self.fs.attrs[2]
        for proc in (18, 19, 20):
            self.call(proc, self.file, status=70)

    def test_exclusive_create_and_rename(self):
        args = self.root + _opaque(b"tmp") + _u(2)
        created = self.call(8, args + _q(123))
        self.assertEqual(self.call(8, args + _q(123)), created)
        self.call(8, args + _q(124), status=17)
        self.call(14, self.root + _opaque(b"tmp") + self.root + _opaque(b"final"))
        self.call(3, self.root + _opaque(b"tmp"), status=2)
        self.assertEqual(self.call(3, self.root + _opaque(b"final"))[:28], created[4:32])

    def test_readdirplus_pages_and_change_verifier(self):
        for name in ("new1", "new2", "new3"):
            self.fs.create(1, name, 0o600, directory=False, exclusive=True)
        self.call(17, self.root + _q(0, 0) + _u(10, 32), status=10005)
        cookie, verifier, names = 0, _q(0), []
        while True:
            result = self.call(17, self.root + _q(cookie) + verifier + _u(1024, 320))
            self.assertLessEqual(len(result) + 4, 320)
            page = _XDR(result)
            page.take(88)
            verifier = page.take(8)
            self.assertEqual(page.u(), 1)
            ino = page.q()
            names.append(page.opaque(255).decode())
            cookie = page.q()
            page.take(88)
            self.assertEqual(page.u(), 1)
            self.assertEqual(page.opaque(64), self.protocol.handle(ino))
            self.assertEqual(page.u(), 0)
            if page.u():
                break
            self.assertLess(len(names), 6)
        self.assertEqual(names, [".", "..", MOVIE, "new1", "new2", "new3"])
        self.fs.attrs[1]["mtime"] += 1
        self.call(16, self.root + _q(cookie) + verifier + _u(4096), status=10003)

    def test_bounded_stream_record_fragments(self):
        left, right = socket.socketpair()
        with left, right:
            left.sendall(_u(3) + b"abc" + _u(0x80000001) + b"d")
            self.assertEqual(nfs._record(right), b"abcd")
            left.sendall(_u(nfs._RECORD + 1))
            with self.assertRaises(nfs._Malformed):
                nfs._record(right)
            left.sendall(bytes(16 * 4))
            with self.assertRaises(nfs._Malformed):
                nfs._record(right)


class EjectTests(unittest.TestCase):
    def setUp(self):
        self.volume = nfs.Volume(MemoryFS(), True, browse=False)
        self.volume._socket = Path("/unused/test-socket")
        self.volume._fsid = 101
        self.volume._source = b"</unused/test-socket>:/Astra FS"
        self.connected = self.visible = True
        self.volume._server = SimpleNamespace(connected=lambda: self.connected)
        self.volume._own_mount = lambda: object() if self.visible else None

    def test_eject_waits_for_kernel_and_single_process(self):
        with patch.object(nfs.subprocess, "Popen") as command:
            child = command.return_value
            child.poll.return_value = None
            self.assertFalse(self.volume.poll_eject())
            self.visible = False
            for _ in range(100):
                self.assertFalse(self.volume.detached())
                self.assertFalse(self.volume.poll_eject())
            command.assert_called_once_with(
                ("/sbin/umount", self.volume._source), **self.volume._command()
            )
            child.kill.assert_not_called()
            child.terminate.assert_not_called()
            child.poll.return_value = 0
            self.assertTrue(self.volume.poll_eject())
            self.assertIsNone(self.volume._unmount)
            self.assertTrue(self.connected)  # stale idle kernel socket
            self.assertTrue(self.volume.detached())

    def test_failed_eject_still_waits_for_idle_kernel_socket(self):
        with patch.object(nfs.subprocess, "Popen") as command:
            command.return_value.poll.return_value = 1
            self.assertFalse(self.volume.poll_eject())
            self.visible = False
            self.assertFalse(self.volume.poll_eject())
            self.assertFalse(self.volume.detached())
            self.connected = False
            self.assertTrue(self.volume.poll_eject())

    def test_successful_eject_cannot_claim_a_still_mounted_volume(self):
        with patch.object(nfs.subprocess, "Popen") as command:
            command.return_value.poll.return_value = 0
            self.assertFalse(self.volume.poll_eject())
            with self.assertRaises(OSError) as busy:
                self.volume.poll_eject()
            self.assertEqual(busy.exception.errno, errno.EBUSY)

    def test_successful_eject_survives_mount_table_inspection_error(self):
        with patch.object(nfs.subprocess, "Popen") as command:
            command.return_value.poll.return_value = 0
            self.assertFalse(self.volume.poll_eject())
            self.visible = False
            with patch.object(self.volume, "_own_mount", side_effect=OSError(errno.EIO, "inspection")):
                with self.assertRaises(OSError):
                    self.volume.poll_eject()
            self.assertIs(self.volume._unmount, command.return_value)
            self.assertTrue(self.volume.poll_eject())

    def test_external_eject_does_not_interrupt_kernel_flush(self):
        with patch.object(nfs.subprocess, "Popen") as command:
            self.visible = False
            self.assertFalse(self.volume.poll_eject())
            self.assertFalse(self.volume.detached())
            self.visible = True  # a busy file aborted the external eject
            self.assertFalse(self.volume.detached())
            self.visible = self.connected = False
            self.assertTrue(self.volume.detached())
            self.assertTrue(self.volume.poll_eject())
            command.assert_not_called()

    def test_busy_eject_keeps_service_for_retry(self):
        with patch.object(nfs.subprocess, "Popen") as command:
            command.return_value.poll.return_value = 1
            self.assertFalse(self.volume.poll_eject())
            with self.assertRaises(OSError) as busy:
                self.volume.poll_eject()
            self.assertEqual(busy.exception.errno, errno.EBUSY)
            self.assertFalse(self.volume.detached())
            self.assertFalse(self.volume.poll_eject())
            self.assertEqual(command.call_count, 2)
            self.visible = self.connected = False
            self.assertTrue(self.volume.poll_eject())


@unittest.skipUnless(LIVE, "Run with --mount on macOS for synthetic kernel tests")
class NativeTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="astra-nfs-test-", dir="/private/tmp"))
        self.point = self.home / "Astra FS"
        self.point.mkdir(mode=0o700)
        self.offline = self.point / "Connect to Astra FS.astradrive"
        self.offline.write_bytes(b'{"action":"connect","v":1}')
        self.fs = MemoryFS()
        self.volume = nfs.Volume(self.fs, True)

    def tearDown(self):
        self.volume.close()
        self.assertIsNone(nfs._mountinfo(self.point))
        self.assertEqual(self.offline.read_bytes(), b'{"action":"connect","v":1}')
        # Never recursively clean a directory that might still hold a mount.
        self.offline.unlink()
        self.point.rmdir()
        self.home.rmdir()

    def test_native_sparse_read_write_busy_retry_and_reconnect(self):
        v = self.volume
        v.mount(self.point)
        self.assertTrue(v.mounted())
        name = v._socket
        self.assertEqual(stat.S_IMODE(name.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(name.parent.stat().st_mode), 0o700)
        entry = nfs._mountinfo(self.point)
        self.assertEqual(entry.flags & 0x10001F, 0x10001E)
        self.assertEqual(entry.source.rsplit(b"/", 1)[1], b"Astra FS")
        self.assertEqual(entry.owner, os.getuid())
        disk = os.statvfs(v._staging)
        mounted = os.statvfs(self.point)
        capacity = disk.f_frsize * disk.f_blocks
        self.assertEqual(mounted.f_frsize * mounted.f_blocks, capacity)
        self.assertLessEqual(
            abs(mounted.f_bavail * mounted.f_frsize - disk.f_bavail * disk.f_frsize),
            max(128 << 20, capacity // 100),
        )
        with socket.socket(socket.AF_UNIX) as peer:
            peer.settimeout(2)
            peer.connect(str(name))
            self.assertEqual(peer.recv(1), b"")  # local user outside the kernel
        self.assertEqual(os.listdir(self.point), [MOVIE])
        movie = self.point / MOVIE
        self.assertEqual(movie.stat().st_size, SIZE)
        self.assertEqual(stat.S_IMODE(movie.stat().st_mode), 0o600)
        offset = SIZE - 131072 + 37
        with movie.open("r+b", buffering=0) as stream:
            fd = stream.fileno()
            self.assertEqual(os.pread(fd, 4096, offset), self.fs.pattern(offset, 4096))
            self.assertEqual(os.pwrite(fd, b"edited", offset), 6)
            os.fsync(fd)
            with self.assertRaises(OSError) as busy:
                v.close()
            self.assertEqual(busy.exception.errno, errno.EBUSY)
            self.assertTrue(v.mounted())
            self.assertEqual(os.pread(fd, 6, offset), b"edited")
        self.assertEqual(self.fs.writes, [(2, offset, b"edited")])
        self.assertLess(sum(n for _, _, n in self.fs.reads), 1 << 20)
        v.close()
        self.assertFalse(v.mounted())
        self.assertFalse(name.parent.exists())
        self.assertIsNone(v._staging)
        self.assertTrue(self.offline.is_file())
        v.mount(self.point)
        with movie.open("rb", buffering=0) as stream:
            self.assertEqual(os.pread(stream.fileno(), 6, offset), b"edited")

    def test_pinned_drive_hides_only_automatic_discovery(self):
        for writable in (True, False):
            with self.subTest(writable=writable):
                self.volume = nfs.Volume(self.fs, writable=writable, browse=False)
                self.volume.mount(self.point)
                entry = nfs._mountinfo(self.point)
                self.assertEqual(entry.flags & 0x10001F, 0x10001E | int(not writable))
                self.assertEqual(entry.owner, os.getuid())
                self.assertEqual(entry.source.rsplit(b"/", 1)[1], b"Astra FS")
                self.assertEqual(os.listdir(self.point), [MOVIE])
                movie = self.point / MOVIE
                with movie.open("rb+" if writable else "rb", buffering=0) as stream:
                    if writable:
                        self.assertEqual(os.pwrite(stream.fileno(), b"pinned", SIZE - 20), 6)
                    self.assertEqual(os.pread(stream.fileno(), 6, SIZE - 20), b"pinned")
                self.volume.close()
                self.assertIsNone(nfs._mountinfo(self.point))
                self.assertTrue(self.offline.is_file())

    def test_native_creation_atomic_save_and_cleanup(self):
        self.volume.mount(self.point)
        folder = self.point / "Shots"
        folder.mkdir(mode=0o700)
        scratch = folder / "cut.tmp"
        final = folder / "cut.blend"
        final.write_bytes(b"old")
        payload = bytes(range(256)) * 1024 + b"end"
        with scratch.open("xb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        self.assertGreaterEqual(max(len(data) for _, _, data in self.fs.writes), 65536)
        scratch.replace(final)
        self.assertEqual(final.read_bytes(), payload)
        self.assertEqual(
            [name for name in os.listdir(folder) if not name.startswith("._")], ["cut.blend"]
        )
        with final.open("rb+") as stream:
            stream.truncate(7)
        self.assertEqual(final.read_bytes(), payload[:7])
        final.unlink()
        folder.rmdir()
        self.assertEqual(os.listdir(self.point), [MOVIE])

    def test_native_nonlocal_refresh(self):
        self.volume.mount(self.point)
        movie = self.point / MOVIE
        added = self.point / "new.txt"
        offset = 1 << 30
        with movie.open("rb", buffering=0) as stream:
            self.assertEqual(os.pread(stream.fileno(), 7, offset), self.fs.pattern(offset, 7))
        self.assertEqual(os.listdir(self.point), [MOVIE])
        self.assertFalse(added.exists())
        # A second writer changes a file in place (same size) and adds a file.
        self.fs.create(1, added.name, 0o600, directory=False, exclusive=True)
        self.fs.write(2, offset, b"changed")
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            with movie.open("rb", buffering=0) as stream:
                actual = os.pread(stream.fileno(), 7, offset)
            if actual == b"changed" and added.exists() and added.name in os.listdir(self.point):
                return
            time.sleep(0.1)
        self.fail("Stale data or directory entries after a remote refresh")

    def test_failed_command_does_not_leave_a_service(self):
        sockets = []

        def failed(*command):
            sockets.append(self.volume._socket)
            return 1

        with patch.object(self.volume, "_run", side_effect=failed), self.assertRaises(OSError):
            self.volume.mount(self.point)
        self.assertEqual(len(sockets), 1)
        self.assertFalse(sockets[0].parent.exists())
        self.assertFalse(self.volume.mounted())

    def test_read_only_external_eject_and_mount_replacement(self):
        self.volume = nfs.Volume(self.fs, writable=False)
        self.volume.mount(self.point)
        self.assertEqual(nfs._mountinfo(self.point).flags & 0x1F, 0x1F)
        self.assertEqual(stat.S_IMODE((self.point / MOVIE).stat().st_mode), 0o400)
        with self.assertRaises(OSError):
            (self.point / "no-write.txt").write_bytes(b"blocked")
        self.assertFalse(self.fs.writes)
        other = nfs.Volume(MemoryFS(), True)
        with self.assertRaises(OSError) as busy:
            other.mount(self.point)
        self.assertEqual(busy.exception.errno, errno.EBUSY)
        subprocess.run(["/sbin/umount", self.point], check=True, timeout=10)
        self.assertFalse(self.volume.mounted())
        try:
            other.mount(self.point)
            self.volume.close()
            self.assertTrue(other.mounted())
        finally:
            other.close()

    def test_unsafe_mountpoint_refused(self):
        alias = self.home / "alias"
        alias.symlink_to(self.point)
        try:
            with self.assertRaises(OSError):
                self.volume.mount(alias)
            with self.assertRaises(OSError):
                nfs._private_dir(alias)
            with nfs._open_private_dir(self.point) as fd:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with self.assertRaises(BlockingIOError):
                    self.volume.mount(self.point)
            self.point.chmod(0o755)
            with self.assertRaises(PermissionError):
                nfs._private_dir(self.point)
            with self.assertRaises(PermissionError):
                self.volume.mount(self.point)
            self.assertFalse(self.volume.mounted())
        finally:
            self.point.chmod(0o700)
            alias.unlink()


if __name__ == "__main__":
    unittest.main(verbosity=2)
