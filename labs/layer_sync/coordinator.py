"""Serialize durable publication and refresh for one experimental ALOG/02 root."""

import contextlib
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import secrets
import stat
import subprocess
from typing import NamedTuple

from scripts.layer_client import Layer
from . import apply, publish

_STATE = ".layer-upload-v1"
_START = 40
_READ = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


class Progress(NamedTuple):
    digest: bytes
    sequence: int
    cursor: int
    behind: bool


class _Snapshot(NamedTuple):
    identity: tuple[int, int]
    end: int
    prefix: str
    final: str
    start_seal: str
    seal: str


def _encode(value):
    return json.dumps(value, separators=(",", ":"), sort_keys=True).encode("ascii")


def _save(directory, record):
    raw = _encode(record)
    temp = _STATE + "." + secrets.token_hex(16)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    fd = os.open(temp, flags, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(sha256(raw).digest() + raw)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temp, _STATE, src_dir_fd=directory, dst_dir_fd=directory)
        os.fsync(directory)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temp, dir_fd=directory)


def _read(directory):
    with os.fdopen(os.open(_STATE, _READ, dir_fd=directory), "rb") as file:
        st = os.fstat(file.fileno())
        if (not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_uid != os.geteuid()
                or st.st_mode & 0o077 or not 32 < st.st_size <= 8192):
            raise ValueError("unsafe layer upload record")
        data = file.read(8193)
        if len(data) != st.st_size or sha256(data[32:]).digest() != data[:32]:
            raise ValueError("damaged layer upload record")
        # A prior process may have died after rename and before directory sync.
        os.fsync(directory)
        return json.loads(data[32:])


def _wal(directory, start, end=None):
    """The WAL tip at 8..40 changes with every sync. Bind the sealed body only."""
    with os.fdopen(os.open("layer.wal", _READ, dir_fd=directory), "rb") as file:
        fcntl.flock(file, fcntl.LOCK_SH)
        st = os.fstat(file.fileno())
        capture = end is None
        if end is None:
            end = st.st_size
        if (not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_uid != os.geteuid()
                or not _START <= start <= end <= st.st_size <= apply.MAX_BYTES
                or file.read(8) != b"ALOG/02\n"):
            raise ValueError("missing or invalid layer log prefix")
        seal = file.read(32)
        file.seek(-32, os.SEEK_END)
        if seal != (file.read(32) if st.st_size > _START else apply.ZERO):
            raise ValueError("unsealed layer log")
        if capture and end > start:
            # A native writer may have died between a complete seal and sync.
            os.fsync(file.fileno())
        file.seek(_START)
        digest = sha256()

        def through(limit):
            while file.tell() < limit:
                block = file.read(min(limit - file.tell(), 1 << 20))
                if not block:
                    raise ValueError("short layer log")
                digest.update(block)
            return digest.hexdigest()

        def tip(at):
            # Freeze the acknowledged batch, even if later writes are queued.
            return (os.pread(file.fileno(), 32, at - 32) if at > _START else apply.ZERO).hex()

        return _Snapshot((st.st_dev, st.st_ino), end, through(start), through(end), tip(start), tip(end))


class Coordinator:
    def __init__(self, root, exporter, mirror):
        self.root = Path(root).resolve(strict=True)
        self.exporter = Path(exporter).resolve(strict=True)
        self.mirror = mirror
        self.base, self.sizes = mirror._base, mirror._sizes
        if self.base is None or self.sizes is None:
            raise ValueError("configure the mirror with a trusted base and file sizes")

    @contextlib.contextmanager
    def _locked(self):
        fd = os.open(self.root, _READ | os.O_DIRECTORY)
        try:
            st = os.fstat(fd)
            if st.st_uid != os.geteuid() or st.st_mode & 0o022:
                raise ValueError("expected an owner-controlled layer directory")
            # The native writer already owns a separate lock on the root.
            flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
            lock = os.open(_STATE + ".lock", flags, 0o600, dir_fd=fd)
            try:
                guard = os.fstat(lock)
                if (not stat.S_ISREG(guard.st_mode) or guard.st_nlink != 1
                        or guard.st_mode & 0o077 or guard.st_uid != os.geteuid()):
                    raise ValueError("unsafe layer upload lock")
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                yield fd
            finally:
                os.close(lock)
        finally:
            os.close(fd)

    def _binding(self, directory, wal):
        st = os.fstat(directory)
        endpoint = getattr(getattr(self.mirror.client, "meta", None), "endpoint_url", None)
        identity = [st.st_dev, st.st_ino, wal, endpoint, self.mirror.bucket, self.mirror.prefix,
                    self.base.hex(), self.sizes]
        return sha256(_encode(identity)).hexdigest()

    def _unchanged(self, directory, start, snapshot):
        if (not os.path.samestat(os.fstat(directory), self.root.lstat())
                or _wal(directory, start, snapshot.end) != snapshot):
            raise ValueError("local root or log changed during publication")

    def _snapshot(self, directory, record, end=None):
        snap = _wal(directory, record["cursor"], end)
        if (not os.path.samestat(os.fstat(directory), self.root.lstat())
                or self._binding(directory, snap.identity) != record["binding"]
                or snap.prefix != record["prefix"]
                or snap.start_seal != record.get("seal", snap.start_seal)):
            raise ValueError("layer identity or acknowledged prefix changed")
        return snap

    def _records(self, record):
        # Older v1 outboxes predate the edit count. Recover it only from the
        # verified prefix, never from all bytes at the current EOF.
        if "records" in record:
            return record["records"]
        end = record["cursor"]
        return 0 if end == _START else len(self._export(_START, end, apply.ZERO, 1)[2])

    def _tool(self, *args):
        run = subprocess.run([self.exporter, *args], env={}, stdin=subprocess.DEVNULL,
                             capture_output=True, timeout=180)
        if run.returncode:
            raise OSError("native layer verification failed")
        return run.stdout

    def _export(self, start, end, parent, number):
        raw = self._tool(self.root, str(start), str(end), parent.hex(), str(number))
        digest = sha256(raw).digest()
        prior, seq, edits = apply.parse_pack(raw, digest, self.base, self.sizes)
        if (prior, seq) != (parent, number):
            raise ValueError("export changed the requested ancestry")
        return raw, digest, edits

    def _verify(self, head, anchor, seq):
        def fetch(key):
            return self.mirror.fetch(bytes.fromhex(key.removeprefix("layers/")))

        return apply.verify_chain(fetch, head, anchor, seq, self.base, self.sizes)

    def initialize(self, *, expected=apply.ZERO):
        """Explicit enrollment. A populated workspace requires exact local replay."""
        with self._locked() as directory:
            try:
                os.stat(_STATE, dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                raise FileExistsError("layer outbox already initialized")
            snapshot = _wal(directory, _START)
            end = snapshot.end
            if self._tool("fingerprint", self.root) != self.base.hex().encode() + b"\n":
                raise ValueError("wrong local layer base")
            sizes = {int(p.name): p.lstat().st_size for p in (self.root / "base").iterdir()}
            if sizes != self.sizes:
                raise ValueError("wrong local layer sizes")
            head, tag = self.mirror.load()
            if head != expected:
                raise publish.Conflict("layer head changed during enrollment")
            number, remote = self._verify(head, apply.ZERO, 0)
            local = [] if end == _START else self._export(_START, end, apply.ZERO, 1)[2]
            if local != remote:
                raise publish.Conflict("local log is not an exact replay of the selected head")
            record = dict(binding=self._binding(directory, snapshot.identity), cursor=end,
                          prefix=snapshot.final, seal=snapshot.seal, records=len(local),
                          head=head.hex(), tag=tag, sequence=number, pending=None)
            self._unchanged(directory, _START, snapshot)
            _save(directory, record)
            return Progress(head, number, end, False)

    def publish_next(self):
        """Acknowledge at most one frozen interval. Never advance over a gap."""
        with self._locked() as directory:
            record = _read(directory)
            intent = record["pending"]
            pos, number = record["cursor"], record["sequence"]
            previous = bytes.fromhex(record["head"]), record["tag"]
            if intent and "receive" in intent:
                raise publish.Conflict(f"retry interrupted refresh at {intent['receive']}")
            snapshot = self._snapshot(directory, record, intent["end"] if intent else None)
            end, final = snapshot.end, snapshot.final
            if number and previous[1] is None:
                raise publish.Conflict("peer advanced, refresh before publishing")
            current = self.mirror.load()
            if not intent:
                if current != previous:
                    raise publish.Conflict("local layer does not own the current head")
                if end == pos:
                    return Progress(previous[0], number, pos, False)
            raw, digest, edits = self._export(pos, end, previous[0], number + 1)
            records = self._records(record) + len(edits)
            del edits
            self._unchanged(directory, pos, snapshot)
            frozen = dict(end=end, prefix=final, digest=digest.hex())
            if intent is None:
                record["pending"] = frozen
                _save(directory, record)
            elif intent != frozen:
                raise ValueError("frozen upload differs from the durable layer log")

            if current == previous:
                self.mirror.publish(raw, previous)
                current = self.mirror.load()
            if current[0] != digest:
                # The ref may have moved after we won. Only a verified descendant
                # proves that *this* candidate was accepted before that move.
                try:
                    self._verify(current[0], digest, number + 1)
                except ValueError:
                    raise publish.Conflict("frozen upload is not on the live chain") from None
            if self.mirror.fetch(digest) != raw:
                raise ValueError("stored layer differs from the frozen upload")
            self._unchanged(directory, pos, snapshot)
            behind = current[0] != digest
            record.update(cursor=end, prefix=final, seal=snapshot.seal, records=records,
                          head=digest.hex(), sequence=number + 1,
                          tag=None if behind else current[1], pending=None)
            _save(directory, record)
            return Progress(digest, number + 1, end, behind)

    def refresh(self, layer_binary, *, expected):
        """Receive one selected descendant, or recover the exact interrupted receive."""
        apply._digest(expected)
        with self._locked() as directory:
            record = _read(directory)
            intent = record["pending"]
            if intent and "receive" not in intent:
                raise publish.Conflict("finish the pending publication first")
            if intent and intent["receive"] != expected.hex():
                raise publish.Conflict(f"retry interrupted refresh at {intent['receive']}")
            pos, seq = record["cursor"], record["sequence"]
            anchor = bytes.fromhex(record["head"])
            snap = self._snapshot(directory, record)
            if snap.end != pos and not intent:
                raise publish.Conflict("local writes are waiting for publication")
            if intent:
                selected = expected, intent["tag"]
            else:
                selected = self.mirror.load()
                if selected[0] != expected or (expected == anchor and selected[1] != record["tag"]):
                    raise publish.Conflict("unexpected layer head or validator")
            number, edits = self._verify(expected, anchor, seq)
            records = self._records(record) + len(edits)
            # All incoming packs share a single local ALOG/02 batch.
            end = pos + (96 + sum(48 + len(body) for _, _, body in edits) if edits else 0)
            if records > apply.MAX_EDITS or end > apply.MAX_BYTES:
                raise ValueError("verified suffix exceeds local WAL capacity")
            if snap.end not in (pos, end):
                raise publish.Conflict("unexpected local edits during refresh")

            with Layer(layer_binary, self.root) as local:
                local.sync()  # Wait for native validation and the exclusive writer lock.
                if self._snapshot(directory, record) != snap:
                    raise publish.Conflict("local writes arrived during refresh")
                if snap.end == pos:
                    pending = apply._preflight(local, edits)
                    if self._tool("fingerprint", self.root) != self.base.hex().encode() + b"\n":
                        raise ValueError("wrong local layer base")
                    if not edits:
                        if self.mirror.load() != selected:
                            raise publish.Conflict("head changed during refresh")
                        return Progress(expected, seq, pos, False)
                    if not intent:
                        record["pending"] = dict(receive=expected.hex(), tag=selected[1])
                        _save(directory, record)
                    if self.mirror.load() != selected:
                        # The WAL is still at its old boundary under both locks.
                        record["pending"] = None
                        _save(directory, record)
                        raise publish.Conflict("head changed before replay")
                    apply._write_batch(local, pending)
                elif self._export(pos, end, anchor, seq + 1)[2] != edits:
                    # Lost SYNC reply or process death. An equal length alone
                    # cannot distinguish an offline edit from the selected batch.
                    raise publish.Conflict("local suffix differs from interrupted refresh")

                current = self.mirror.load()
                behind = current != selected
                if behind:
                    if current[0] == expected:
                        raise publish.Conflict("layer validator changed during refresh")
                    self._verify(current[0], expected, number)
                local.sync()
                after = self._snapshot(directory, record)
                if after.end != end:
                    raise publish.Conflict("unexpected local refresh boundary")
                record.update(head=expected.hex(), sequence=number, records=records,
                              cursor=end, prefix=after.final, seal=after.seal,
                              tag=None if behind else selected[1], pending=None)
                _save(directory, record)
                return Progress(expected, number, end, behind)
