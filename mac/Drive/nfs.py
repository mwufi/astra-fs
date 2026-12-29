"""A private macOS NFSv3 volume for one Astra workspace.

Only Apple's kernel client can connect, over a fresh AF_UNIX stream socket.
There is no IP listener, system export, portmapper or privileged installer.
The backend must journal workspace writes durably before acknowledging them.
Finder's session-local AppleDouble metadata never enters workspace history.

Wire formats: RFC 1813 (NFSv3 and MOUNT v3), RFC 5531 (ONC RPC).
"""

from __future__ import annotations

import collections
import contextlib
import ctypes
import errno
import fcntl
import hashlib
import hmac
import os
import re
import secrets
import socket
import socketserver
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

_NFS = 100003
_MOUNT = 100005
_READ = 64 << 10
_WRITE = 128 << 10
_RECORD = 256 << 10
_MAX_SIZE = (1 << 63) - 1
# Procedure numbers -> number of absent optional attributes in an error
# response. A weak cache consistency (WCC) record has two such fields.
_ERROR_ATTRS = (0, 0, 2, 1, 1, 1, 1, 2, 2, 2, 2, 2, 2, 2, 4, 3, 1, 1, 1, 1, 1, 2)
_MUTATIONS = frozenset((2, 7, 8, 9, 10, 11, 12, 13, 14, 15))
_SILLY_NAME = re.compile(r"\.nfs\.[0-9a-f]{8}\.[0-9a-f]{4,5}")
_STATUS = {
    errno.EPERM: 1,
    errno.ENOENT: 2,
    errno.EIO: 5,
    errno.ENXIO: 6,
    errno.EACCES: 13,
    errno.EEXIST: 17,
    errno.EXDEV: 18,
    errno.ENODEV: 19,
    errno.ENOTDIR: 20,
    errno.EISDIR: 21,
    errno.EINVAL: 22,
    errno.EFBIG: 27,
    errno.ENOSPC: 28,
    errno.EROFS: 30,
    errno.EMLINK: 31,
    errno.ENAMETOOLONG: 63,
    errno.ENOTEMPTY: 66,
    errno.EDQUOT: 69,
    errno.ESTALE: 70,
    errno.ENOTSUP: 10004,
}


def _u(*values):
    return struct.pack(f"!{len(values)}I", *values)


def _q(*values):
    return struct.pack(f"!{len(values)}Q", *values)


def _opaque(data):
    return _u(len(data)) + data + bytes(-len(data) % 4)


class _Malformed(Exception):
    pass


class _Status(Exception):
    pass


class _XDR:
    """A cursor over one complete, bounded RPC request."""

    def __init__(self, data):
        self.data = data
        self.pos = 0

    def take(self, length):
        start = self.pos
        self.pos += length
        if self.pos > len(self.data):
            raise _Malformed
        return self.data[start : self.pos]

    def u(self, maximum=0xFFFFFFFF):
        value = struct.unpack("!I", self.take(4))[0]
        if value > maximum:
            raise _Malformed
        return value

    def q(self):
        return struct.unpack("!Q", self.take(8))[0]

    def opaque(self, maximum):
        length = self.u(maximum)
        data = self.take(length)
        if any(self.take(-length % 4)):
            raise _Malformed
        return data

    def done(self):
        if self.pos != len(self.data):
            raise _Malformed

    def name(self, *, lookup=False):
        raw = self.opaque(1024)
        if len(raw) > 255:
            raise _Status(63)
        if not raw or b"/" in raw or b"\x00" in raw or not lookup and raw in (b".", b".."):
            raise _Status(22)
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            raise _Status(22) from None

    def timestamp(self):
        return self.u() * 1_000_000_000 + self.u(999_999_999)

    def settime(self):
        how = self.u(2)
        if how == 2:
            return self.timestamp()
        return time.time_ns() if how == 1 else None

    def attributes(self):
        mode = self.u() & 0o700 if self.u(1) else None
        for expected in (os.geteuid(), os.getegid()):
            if self.u(1) and self.u() != expected:
                raise _Status(1)
        size = self.q() if self.u(1) else None
        if size is not None and size > _MAX_SIZE:
            raise _Status(27)
        self.settime()  # Access times are not stored.
        return {"mode": mode, "size": size, "mtime": self.settime()}


def _time(ns):
    return _u(*divmod(max(0, min(ns, (1 << 32) * 1_000_000_000 - 1)), 1_000_000_000))


def _capacity(total, free, available, unit=1):
    # A backing filesystem can report negative availability when over quota.
    # Keep the NFS unsigned counters ordered and representable as signed off_t.
    total = max(0, min(total, _MAX_SIZE // unit))
    free = max(0, min(free, total))
    available = max(0, min(available, free))
    return _q(total * unit, free * unit, available * unit)


class _Protocol:
    def __init__(self, fs, writable, staging):
        self.fs, self.writable, self.staging = fs, writable, staging
        self.share = f"/slot-{secrets.token_hex(8)}/Astra FS"
        self.mounting = True
        self.key = secrets.token_bytes(32)
        self.verifier = secrets.token_bytes(8)
        self.replies = collections.OrderedDict()
        self.exclusive = collections.OrderedDict()
        self.probes = collections.OrderedDict()
        self.retained = {}
        self.unlinked = set()
        self.lock = threading.Lock()
        self._idle = threading.Condition()
        self._reads = 0

    def handle(self, ino):
        return _q(ino) + hmac.digest(self.key, _q(ino), "sha256")[:16]

    def inode(self, args):
        handle = args.opaque(64)
        if len(handle) != 24:
            raise _Status(10001)  # BADHANDLE
        ino = struct.unpack("!Q", handle[:8])[0]
        if not hmac.compare_digest(handle, self.handle(ino)):
            raise _Status(70)  # STALE
        return ino

    def _mode(self, attr):
        return attr["mode"] & (0o700 if self.writable else 0o500)

    def _attr(self, ino, attr):
        directory = attr["kind"] == "dir"
        # Only a live kernel hold has no application link. A recovered name
        # on a new mount and an explicitly renamed conflict copy have one.
        unlinked = ino in self.unlinked and attr.get("retained", False)
        return (
            _u(
                2 if directory else 5 if attr["kind"] == "link" else 1,
                self._mode(attr),
                2 if directory else int(not unlinked),
                os.geteuid(),
                os.getegid(),
            )
            + _q(attr["size"], attr["size"])
            + _u(0, 0)
            + _q(1, ino)
            + _time(attr["mtime"]) * 3
        )

    def _post(self, ino, attr=None):
        # Optional attributes may disappear after the operation has succeeded.
        try:
            return _u(1) + self._attr(ino, attr if attr is not None else self.fs.getattr(ino))
        except OSError:
            return _u(0)

    def _wcc(self, ino):
        return _u(0) + self._post(ino)

    def _access(self, ino, requested):
        attr = self.fs.getattr(ino)
        directory = attr["kind"] == "dir"
        mode = self._mode(attr)
        allowed = 1 if mode & 0o400 else 0
        if mode & 0o200:
            allowed |= 4 | 8  # MODIFY, EXTEND
            if directory and mode & 0o100:
                allowed |= 16  # DELETE
        if mode & 0o100:
            allowed |= 2 if directory else 32  # LOOKUP or EXECUTE
        return self._post(ino, attr) + _u(allowed & requested)

    def _create(self, parent, args, directory):
        name = args.name()
        how = 1 if directory else args.u(2)
        if how == 2:
            verifier = args.take(8)
            attrs = {}
        else:
            attrs = args.attributes()
        args.done()
        mode = attrs.get("mode")
        if mode is None:
            mode = 0o700 if directory else 0o600
        try:
            ino = self.fs.create(parent, name, mode, directory=directory, exclusive=how != 0)
        except FileExistsError:
            if how != 2:
                raise
            ino = self.fs.lookup(parent, name)
            if self.exclusive.get(ino) != verifier:
                raise
        if how == 2:
            self.exclusive[ino] = verifier
            if len(self.exclusive) > 256:
                self.exclusive.popitem(last=False)
        elif (not directory and attrs["size"] is not None) or attrs["mtime"] is not None:
            self.fs.setattr(ino, **attrs)
        self.probes.pop((parent, name), None)
        return _u(1) + _opaque(self.handle(ino)) + self._post(ino) + self._wcc(parent)

    def _readdir(self, ino, args, plus):
        cookie, previous = args.q(), args.take(8)
        dir_count = args.u()
        max_count = min(args.u() if plus else dir_count, _READ)
        args.done()
        attr = self.fs.getattr(ino)
        verifier = _time(attr["mtime"])
        if cookie and previous != verifier:
            raise _Status(10003)  # BAD_COOKIE
        names = self.fs.readdir(ino)
        if cookie > len(names) + 2:
            raise _Status(10003)
        output = bytearray(self._post(ino, attr) + verifier)
        index = cookie
        while index < len(names) + 2:
            if index == 0:
                name, child = ".", ino
            elif index == 1:
                name, child = "..", self.fs.lookup(ino, "..")
            else:
                name, child = names[index - 2]
            entry = _u(1) + _q(child) + _opaque(name.encode("utf-8")) + _q(index + 1)
            dir_count -= len(entry)
            if plus:
                entry += self._post(child) + _u(1) + _opaque(self.handle(child))
            if dir_count < 0 or len(output) + len(entry) + 12 > max_count:
                if index == cookie:
                    raise _Status(10005)  # TOOSMALL
                break
            output.extend(entry)
            index += 1
        return bytes(output) + _u(0, int(index == len(names) + 2))

    def _nfs(self, proc, args):
        ino = self.inode(args)
        if proc in _MUTATIONS and not self.writable:
            raise _Status(30)
        if proc == 1:  # GETATTR
            args.done()
            return self._attr(ino, self.fs.getattr(ino))
        if proc == 2:  # SETATTR
            attrs = args.attributes()
            guard = args.timestamp() if args.u(1) else None
            args.done()
            # A metadata-only copy can set access time or restate the owner.
            # Neither is persisted. Do not dirty a pending file in that case.
            changed = any(value is not None for value in attrs.values())
            if guard is not None or not changed:
                current = self.fs.getattr(ino)
                if guard is not None and guard != current["mtime"]:
                    raise _Status(10002)  # NOT_SYNC
                if not changed:
                    return _u(0) + self._post(ino, current)
            self.fs.setattr(ino, **attrs)
            return self._wcc(ino)
        if proc == 3:  # LOOKUP
            name = args.name(lookup=True)
            args.done()
            try:
                child = self.fs.lookup(ino, name)
            except FileNotFoundError:
                # Darwin probes a fresh name before parking an open inode.
                # CREATEs and existing .nfs files remain ordinary user files.
                if _SILLY_NAME.fullmatch(name):
                    self.probes[ino, name] = None
                    self.probes.move_to_end((ino, name))
                    if len(self.probes) > 64:
                        self.probes.popitem(last=False)
                raise
            self.probes.pop((ino, name), None)
            return _opaque(self.handle(child)) + self._post(child) + self._post(ino)
        if proc == 4:  # ACCESS
            requested = args.u()
            args.done()
            return self._access(ino, requested)
        if proc == 5:  # READLINK
            args.done()
            target = self.fs.readlink(ino)
            return self._post(ino) + _opaque(target.encode("utf-8"))
        if proc == 6:  # READ
            pos, count = args.q(), min(args.u(), _READ)
            args.done()
            if pos > _MAX_SIZE:
                raise _Status(27)
            combined = getattr(self.fs, "read_with_attrs", None)
            if combined is not None:
                data, attr = combined(ino, pos, count)
            else:
                data = self.fs.read(ino, pos, count)
                attr = self.fs.getattr(ino)
            eof = pos + len(data) >= attr["size"]
            if len(data) > count or (count and not data and not eof):
                raise _Status(5)
            return self._post(ino, attr) + _u(len(data), int(eof)) + _opaque(data)
        if proc == 7:  # WRITE
            pos, count = args.q(), args.u()
            args.u(2)  # Every accepted write is durable, even UNSTABLE.
            data = args.opaque(_WRITE)
            args.done()
            if count != len(data):
                raise _Status(22)
            if pos + count > _MAX_SIZE:
                raise _Status(27)
            n = self.fs.write(ino, pos, data)
            if not (0 <= n <= count) or (not n and count):
                raise _Status(5)
            return self._wcc(ino) + _u(n, 2) + self.verifier
        if proc in (8, 9):  # CREATE or MKDIR
            return self._create(ino, args, proc == 9)
        if proc == 10:  # SYMLINK
            name = args.name()
            attrs = args.attributes()
            raw = args.opaque(4095)
            args.done()
            if attrs["size"] is not None:
                raise _Status(22)
            try:
                target = raw.decode("utf-8")
            except UnicodeDecodeError:
                raise _Status(22) from None
            child = self.fs.symlink(ino, name, target)
            self.probes.pop((ino, name), None)
            return _u(1) + _opaque(self.handle(child)) + self._post(child) + self._wcc(ino)
        if proc in (12, 13):  # REMOVE or RMDIR
            name = args.name()
            args.done()
            held = self.retained.get((ino, name))
            if held is not None and proc == 12:
                self.fs.remove(ino, name, retained_ino=held)
                del self.retained[ino, name]
                self.unlinked.discard(held)
            else:
                self.fs.remove(ino, name, directory=proc == 13)
            return self._wcc(ino)
        if proc == 14:  # RENAME
            name, dest, new = args.name(), self.inode(args), args.name()
            args.done()
            if ino == dest and (dest, new) in self.probes and hasattr(self.fs, "_retain_nfs"):
                # A previous holder can still send REMOVE after a deliberate
                # rename. Never give its guard to a second open file.
                if (ino, new) in self.retained:
                    raise _Status(17)
                if len(self.retained) >= 8192:
                    raise _Status(28)
                held = self.fs.rename(ino, name, dest, new, nfs_hold=True)
                if held is not None:
                    self.retained[ino, new] = held
                    self.unlinked.add(held)
            else:
                self.fs.rename(ino, name, dest, new)
            self.probes.pop((dest, new), None)
            return self._wcc(ino) + self._wcc(dest)
        if proc in (16, 17):  # READDIR or READDIRPLUS
            return self._readdir(ino, args, proc == 17)
        if proc == 18:  # FSSTAT: local journal space bounds new writes.
            args.done()
            attr = self.fs.getattr(ino)
            disk = os.statvfs(self.staging)
            unit = disk.f_frsize or disk.f_bsize
            space = _capacity(disk.f_blocks, disk.f_bfree, disk.f_bavail, unit)
            files = _capacity(disk.f_files, disk.f_ffree, disk.f_favail)
            return self._post(ino, attr) + space + files + _u(0)
        if proc == 19:  # FSINFO
            args.done()
            return (
                self._post(ino, self.fs.getattr(ino))
                + _u(_READ, _READ, 4096, _WRITE, _WRITE, 4096, 16384)
                + _q(_MAX_SIZE)
                + _u(0, 1, 0x1A)
            )
        if proc == 20:  # PATHCONF
            args.done()
            return self._post(ino, self.fs.getattr(ino)) + _u(1, 255, 1, 1, 0, 1)
        if proc == 21:  # COMMIT
            args.q()
            args.u()
            args.done()
            self.fs.fsync(ino)
            return self._wcc(ino) + self.verifier
        raise _Status(10004)  # No hard links, devices, pipes or special nodes.

    def _mount(self, proc, args):
        if proc not in (1, 3):
            return _u(3)  # PROC_UNAVAIL
        requested = args.opaque(1024)
        args.done()
        if proc == 3:
            return _u(0)  # UMNT is advisory. Check the kernel mount table on close.
        if not self.mounting or requested != self.share.encode():
            return _u(0, 13)
        self.mounting = False
        return _u(0, 0) + _opaque(self.handle(1)) + _u(1, 1)

    @staticmethod
    def _authorized(flavor, data):
        if flavor != 1:  # AUTH_SYS
            return False
        creds = _XDR(data)
        creds.u()  # Stamp
        creds.opaque(255)
        uid = creds.u()
        creds.u()  # Primary group
        creds.take(4 * creds.u(16))
        creds.done()
        return uid in (0, os.geteuid())

    def request(self, data):
        args = _XDR(data)
        args.received = data.received if isinstance(data, _Call) else time.monotonic()
        xid = args.u()
        prefix = _u(xid, 1, 0, 0, 0)  # REPLY, MSG_ACCEPTED, empty verifier
        try:
            if args.u() != 0:
                raise _Malformed
            if args.u() != 2:
                return _u(xid, 1, 1, 0, 2, 2)  # RPC_MISMATCH
            program, version, proc = args.u(), args.u(), args.u()
            auth, creds = args.u(), args.opaque(400)
            args.u()
            args.opaque(400)
            if program not in (_NFS, _MOUNT):
                return prefix + _u(1)
            # The macOS unmount notification uses the v1 UMNT procedure,
            # whose arguments and reply match v3. Never grant a v1 mount.
            if version != 3 and (program, version, proc) != (_MOUNT, 1, 3):
                return prefix + _u(2, 3, 3)
            if proc == 0:
                args.done()
                return prefix + _u(0)
            if not self._authorized(auth, creds):
                return _u(xid, 1, 1, 1, 5)  # AUTH_TOOWEAK
            with self.lock:
                # Hold admission closed while draining earlier READs. Only READ
                # leaves this lock, so LOOKUP probes and replay stay serialized.
                if program == _MOUNT or proc not in (1, 6):
                    with self._idle:
                        self._idle.wait_for(lambda: self._reads == 0)
                if program == _MOUNT:
                    return prefix + self._mount(proc, args)
                if proc >= len(_ERROR_ATTRS):
                    return prefix + _u(3)
                if proc != 6:
                    return prefix + _u(0) + self._dispatch(proc, args)
                with self._idle:
                    self._reads += 1
            try:
                return prefix + _u(0) + self._dispatch(proc, args)
            finally:
                with self._idle:
                    self._reads -= 1
                    if not self._reads:
                        self._idle.notify_all()
        except _Malformed:
            return prefix + _u(4)  # GARBAGE_ARGS

    def _dispatch(self, proc, args):
        # A slow gateway can cause the kernel to resend a non-idempotent RPC.
        # Retain only small mutation replies, never file payloads.
        if proc in _MUTATIONS:
            key = hashlib.sha256(args.data).digest()
            saved = self.replies.get(key)
            if saved and saved[0] > args.received:
                return saved[1]
        try:
            result = _u(0) + self._nfs(proc, args)
        except _Malformed:
            raise
        except _Status as exc:
            result = _u(exc.args[0]) + bytes(4 * _ERROR_ATTRS[proc])
        except OSError as exc:
            result = _u(_STATUS.get(exc.errno, 5)) + bytes(4 * _ERROR_ATTRS[proc])
        except Exception:  # noqa: BLE001 - RPC boundary maps unexpected failures to EIO.
            # Never expose backend diagnostics, paths or credentials to clients.
            result = _u(5) + bytes(4 * _ERROR_ATTRS[proc])
        if proc in _MUTATIONS:
            self.replies[key] = (time.monotonic() + 60, result)
            if len(self.replies) > 256:
                self.replies.popitem(last=False)
        return result


def _kernel_peer(client):
    # Kernel-initiated AF_LOCAL connections have peer UID 0 even when mounted
    # by an unprivileged user. Never trust the caller-supplied RPC UID alone.
    uid, gid = ctypes.c_uint32(), ctypes.c_uint32()
    getpeereid = ctypes.CDLL(None).getpeereid
    return getpeereid(client.fileno(), ctypes.byref(uid), ctypes.byref(gid)) == 0 and uid.value == 0


def _receive(client, length, deadline):
    data = bytearray()
    while len(data) < length:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        client.settimeout(remaining)
        part = client.recv(length - len(data))
        if not part:
            raise EOFError
        data.extend(part)
    return data


class _Call(bytes):
    """Timestamp a complete RPC before either READ barrier can delay replay."""

    def __init__(self, data):
        self.received = time.monotonic()


def _record(client, record_type=bytes):
    # Idle mounts must survive a long sleep. Once a record starts, limit both
    # its size and how long the peer can occupy a worker with partial data.
    client.settimeout(None)
    first = client.recv(1)
    if not first:
        raise EOFError
    deadline = time.monotonic() + 15
    data = bytearray()
    for _ in range(16):
        marker = struct.unpack("!I", first + _receive(client, 4 - len(first), deadline))[0]
        first = b""
        count = marker & 0x7FFFFFFF
        if len(data) + count > _RECORD:
            raise _Malformed
        data.extend(_receive(client, count, deadline))
        if marker & 0x80000000:
            return record_type(data)
    raise _Malformed


class _Worker(socketserver.BaseRequestHandler):
    _LIMIT = 4
    # CALL, RPC v2, NFS v3, GETATTR or READ. The XID precedes these words.
    _GETATTR = _u(0, 2, _NFS, 3, 1)
    _READ = _u(0, 2, _NFS, 3, 6)

    class _Reader:
        """Wait indefinitely for the first byte without changing the shared fd to blocking."""

        def __init__(self, client):
            import select

            self.recv = client.recv
            self.timeout = client.settimeout
            self.ready = select.poll()
            self.ready.register(client, select.POLLIN)

        def settimeout(self, seconds):
            if seconds is None:
                self.ready.poll()
            else:
                self.timeout(seconds)

    def handle(self):
        from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

        client = self.request
        reader = self._Reader(client)
        send_lock = threading.Lock()

        def abort():
            # Wake an idle reader on background failure, even if the peer stays open.
            with contextlib.suppress(OSError):
                client.shutdown(socket.SHUT_RDWR)

        def exchange(data):
            try:
                reply = self.server.protocol.request(data)
            except BaseException:
                abort()
                raise
            with send_lock:
                try:
                    sender.sendall(_u(len(reply) | 0x80000000) + reply)
                except BaseException:
                    abort()  # A partial frame makes the entire stream unusable.
                    raise

        # dup separates Python timeouts, but both wrappers share O_NONBLOCK.
        client.settimeout(15)
        with client.dup() as sender, ThreadPoolExecutor(self._LIMIT) as pool:
            sender.settimeout(15)
            pending = set()
            try:
                while True:
                    if len(pending) == self._LIMIT:
                        done, pending = wait(pending, return_when=FIRST_COMPLETED)
                        for task in done:
                            task.result()
                    data = _record(reader, _Call)
                    # A CALL needs at least ten words. Protocol still validates every call.
                    call = data[4:24] if len(data) >= 40 else None
                    if call == self._READ:
                        pending.add(pool.submit(exchange, data))
                        continue
                    # GETATTR needs only local metadata. Keep it on the socket
                    # thread. All other procedures are stream ordering barriers.
                    if call != self._GETATTR:
                        for task in pending:
                            task.result()
                        pending.clear()
                    exchange(data)
            except (OSError, EOFError, _Malformed):
                return


class _Server(socketserver.ThreadingUnixStreamServer):
    def __init__(self, name, protocol):
        self.protocol = protocol
        self.clients = set()
        self.lock = threading.Lock()
        super().__init__(name, _Worker)

    def server_activate(self):
        os.chmod(self.server_address, 0o600)
        super().server_activate()

    def verify_request(self, request, client_address):
        if not _kernel_peer(request):
            return False
        with self.lock:
            if len(self.clients) >= 8:
                return False
            self.clients.add(request)
            return True

    def close_request(self, request):
        with self.lock:
            self.clients.discard(request)
        super().close_request(request)

    def handle_error(self, request, client_address):
        # socketserver's default traceback can include sensitive backend errors.
        pass

    def connected(self):
        with self.lock:
            return bool(self.clients)

    def stop(self):
        self.shutdown()
        with self.lock:
            for client in self.clients:
                with contextlib.suppress(OSError):
                    client.shutdown(socket.SHUT_RDWR)
        self.server_close()  # Wait for active operations before closing the journal.


class _StatFS(ctypes.Structure):
    """Darwin 64-bit struct statfs from <sys/mount.h>."""

    _fields_ = [
        ("sizes", ctypes.c_uint64 * 6),
        ("fsid", ctypes.c_uint64),
        ("owner", ctypes.c_uint32),
        ("kind", ctypes.c_uint32),
        ("flags", ctypes.c_uint32),
        ("subtype", ctypes.c_uint32),
        ("fstype", ctypes.c_char * 16),
        ("point", ctypes.c_char * 1024),
        ("source", ctypes.c_char * 1024),
        ("reserved", ctypes.c_uint32 * 8),
    ]


def _mountinfo(point):
    # MNT_NOWAIT reads cached metadata without touching a potentially busy
    # volume. Avoid parsing localized or ambiguous mount command output.
    libc = ctypes.CDLL(None, use_errno=True)
    getmounts = getattr(libc, "getmntinfo_r_np$INODE64", libc.getmntinfo_r_np)
    table = ctypes.POINTER(_StatFS)()
    count = getmounts(ctypes.byref(table), 2)
    if count <= 0:
        raise OSError(ctypes.get_errno() or errno.EIO, "Unable to inspect mounted volumes")
    try:
        for index in range(count):
            if table[index].point == os.fsencode(point):
                return _StatFS.from_buffer_copy(table[index])
        return None
    finally:
        libc.free(table)


@contextlib.contextmanager
def _open_private_dir(path):
    # O_NOFOLLOW_ANY rejects symlinks at *any* component on macOS.
    flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW_ANY", 0x20000000)
    fd = os.open(path, flags)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise PermissionError(errno.EACCES, "Expected a private drive directory")
        canonical = fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024)).split(b"\0")[0]
        if canonical != os.fsencode(path):
            raise PermissionError(errno.EACCES, "Expected the canonical drive path")
        yield fd
    finally:
        os.close(fd)


def _private_dir(path):
    """Validate immediately, for callers that do not need a directory fd."""
    with _open_private_dir(path):
        pass


class Volume:
    """One unprivileged native mount. The app owns the underlying directory.

    Default to a volume inside a pinned desktop folder. Darwin unconditionally
    uses "<socket>:/export" as the AF_LOCAL source, which Finder can mislabel
    as "<" under Locations. MNT_DONTBROWSE suppresses that duplicate entry.
    """

    def __init__(self, fs, writable, *, readahead=0, browse=False):
        if (
            not isinstance(writable, bool)
            or not isinstance(browse, bool)
            or readahead not in (0, 1, 2)
        ):
            raise ValueError("Invalid drive options")
        self.fs = fs
        self.writable = writable
        self.readahead = int(readahead)
        self.browse = browse
        self._server = self._socket = self._point = self._source = self._fsid = None
        self._staging = None
        self._unmount = None
        self._ejected = False
        self._lifecycle = threading.RLock()

    def _own_mount(self):
        if self._point is None or self._source is None:
            return None
        entry = _mountinfo(self._point)
        if (
            entry is not None
            and entry.fstype == b"nfs"
            and entry.owner == os.geteuid()
            and entry.source == self._source
            and self._fsid in (None, entry.fsid)
        ):
            # Cleanup after a failed mount command may be our first proof
            # that the kernel has already attached this exact volume.
            self._fsid = entry.fsid
            return entry
        return None

    def mounted(self):
        with self._lifecycle:
            return self._own_mount() is not None

    def _command(self):
        env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": str(self._socket.parent)}
        return {
            "env": env,
            "cwd": self._socket.parent,
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
        }

    def _run(self, *argv):
        try:
            return subprocess.run(argv, check=False, timeout=20, **self._command()).returncode
        except subprocess.TimeoutExpired:
            raise OSError(errno.ETIMEDOUT, "Drive command timed out") from None

    def mount(self, point: Path) -> None:
        """Mount an existing private directory. Its offline contents are preserved."""
        if sys.platform != "darwin" or os.geteuid() == 0:
            raise OSError(errno.ENOTSUP, "Use a standard macOS user account")
        with self._lifecycle:
            if self._socket is not None or _mountinfo(point) is not None:
                raise OSError(errno.EBUSY, "Drive is already mounted")
            self._ejected = False
            self._socket = Path(tempfile.mkdtemp(prefix="astra-nfs-", dir="/private/tmp")) / "rpc"
            try:
                # Pin the underlying host filesystem. A later FSSTAT must never
                # follow a renamed path or recurse into the served mount.
                with _open_private_dir(point.parent) as parent:
                    self._staging = os.dup(parent)
                protocol = _Protocol(self.fs, self.writable, self._staging)
                self._server = _Server(str(self._socket), protocol)
                self._thread = threading.Thread(
                    target=self._server.serve_forever, args=(0.05,), daemon=True
                )
                self._thread.start()
                self._point = point
                self._source = f"<{self._socket}>:{protocol.share}".encode()
                # macOS mount_nfs maps an empty host and pathname-valued ports
                # to AF_LOCAL. Never fall back to IP or use a system NFS daemon.
                options = (
                    f"vers=3,proto=ticotsord,port={self._socket},mountport={self._socket},"
                    f"retrycnt=0,locallocks,noresvport,sync,noquota,nfc,nosuid,nodev,noexec,"
                    f"soft,intr,timeo=50,retrans=3,readahead={self.readahead},"
                    f"rsize={_READ},wsize={_WRITE},actimeo=1,acrootdirmin=1,acrootdirmax=1"
                    + ("" if self.writable else ",ro")
                    + ("" if self.browse else ",nobrowse")
                )
                with _open_private_dir(point) as fd:
                    # A second process could have started since our first check.
                    # Never stack a new drive on an existing mount.
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    if not os.path.samestat(os.fstat(self._staging), os.lstat(point.parent)):
                        raise OSError(errno.ESTALE, "Drive directory changed")
                    if _mountinfo(point) is not None:
                        raise OSError(errno.EBUSY, "Drive is already mounted")
                    found = os.stat(point.name, dir_fd=self._staging, follow_symlinks=False)
                    if not os.path.samestat(os.fstat(fd), found):
                        raise OSError(errno.ESTALE, "Drive mountpoint changed")
                    rc = self._run("/sbin/mount_nfs", "-o", options, ":" + protocol.share, point)
                entry = self._own_mount()
                if rc or entry is None or protocol.mounting:
                    raise OSError(errno.EIO, "macOS could not mount the private Astra drive")
                # MNT_RDONLY, SYNCHRONOUS, NOEXEC, NOSUID, NODEV, DONTBROWSE.
                expected = 0x1E | int(not self.writable) | (0 if self.browse else 0x100000)
                if (entry.flags & 0x10001F) != expected:
                    raise OSError(errno.EACCES, "Unsafe drive mount options")
            except BaseException:
                self.close()
                raise

    def detached(self):
        """An external eject can disappear from getfsstat before VFS_SYNC."""
        with self._lifecycle:
            if self._unmount is not None or self.mounted():
                return False
            return self._ejected or self._fsid is None or not self._server.connected()

    def poll_eject(self):
        """Start one normal eject. Keep serving the kernel until it finishes."""
        with self._lifecycle:
            if self._unmount is not None:
                result = self._unmount.poll()
                if result is None:
                    return False
                # Keep the child result if mount-table inspection fails;
                # a later poll can then confirm the successful eject.
                if self.mounted():
                    self._unmount = None
                    raise OSError(errno.EBUSY, "Close open files before ejecting the Astra drive")
                self._unmount = None
                # A successful normal umount has finished the kernel's VFS
                # teardown. Its AF_LOCAL socket can remain connected while
                # idle; waiting for that socket would strand a detached drive.
                if result == 0:
                    self._ejected = True
                    return True
            elif self.mounted():
                # Address this session's unique socket, never a replacement
                # volume at the same path. Do not kill a blocked system call.
                self._unmount = subprocess.Popen(
                    ("/sbin/umount", self._source), **self._command()
                )
                return False
            return self.detached()

    def close(self, *, wait_for_eject=False) -> None:
        """Leave a busy mount running, so the user can close files and retry."""
        with self._lifecycle:
            if self._socket is None:
                return
            while True:
                try:
                    if self.poll_eject():
                        break
                except OSError:
                    # The helper must keep serving a confirmed mount even
                    # when unwinding another error. A failed startup has no
                    # confirmed fsid and must still return to its caller.
                    if not wait_for_eject or self._fsid is None:
                        raise
                    time.sleep(2)
                else:
                    time.sleep(0.05)
            if self._server is not None:
                if self._thread.ident is None:
                    self._server.server_close()
                else:
                    self._server.stop()
                    self._thread.join()
            if self._staging is not None:
                os.close(self._staging)
                self._staging = None
            with contextlib.suppress(FileNotFoundError):
                self._socket.unlink()
            with contextlib.suppress(FileNotFoundError):
                self._socket.parent.rmdir()
            self._server = self._socket = self._point = self._source = self._fsid = None
