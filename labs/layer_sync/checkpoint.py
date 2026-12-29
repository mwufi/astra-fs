"""Offline, create-only APACK01 checkpoint of an already replayed private peer."""

from contextlib import contextmanager, nullcontext
import fcntl
from hashlib import sha256
import os
from pathlib import Path
import stat
import struct
import tempfile
from typing import NamedTuple

from scripts.layer_client import Layer, MAX_IO
from scripts.layer_roundtrip import _chain, _fingerprint, _tool, _validate
from . import apply, publish

_STAGING = ".building-"
_MAGIC = b"ACKPT01\n"
_FORMAT = struct.Struct("<8s32s32sQ32s")


class Manifest(NamedTuple):
    old_base: bytes
    head: bytes
    sequence: int
    new_base: bytes

    def encode(self):
        return _FORMAT.pack(_MAGIC, *self)

    @property
    def digest(self):
        return sha256(self.encode()).digest()


@contextmanager
def _directory(path, lock=None):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if lock is not None:
            fcntl.flock(fd, lock | fcntl.LOCK_NB)
        yield fd
    finally:
        os.close(fd)


def _finished_path(destination):
    path = Path(destination)
    name = path.resolve(strict=True).name if path.name in ("", "..") else path.name
    if name.casefold().startswith(_STAGING):
        raise ValueError("reserved checkpoint staging name")
    return path


def verify(exporter, destination, *, expected):
    """Check a finished base against a separately trusted manifest digest, offline."""
    return _verify_contents(exporter, _finished_path(destination), expected=expected)


def _verify_contents(exporter, destination, *, expected):
    apply._digest(expected)
    with _directory(destination) as root:
        if set(os.listdir(root)) != {"base", "checkpoint"}:
            raise ValueError("unexpected checkpoint contents")
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open("checkpoint", flags, dir_fd=root), "rb") as file:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != _FORMAT.size:
                raise ValueError("invalid checkpoint file")
            data = file.read(_FORMAT.size + 1)
        if len(data) != _FORMAT.size or sha256(data).digest() != expected:
            raise ValueError("wrong checkpoint digest")
        magic, old_base, head, sequence, new_base = _FORMAT.unpack(data)
        if magic != _MAGIC or not sequence or head == apply.ZERO:
            raise ValueError("invalid checkpoint header")
        if _fingerprint(exporter, destination) != new_base:
            raise ValueError("wrong checkpoint base")
        return Manifest(old_base, head, sequence, new_base)


def _image(reader, sizes, output):
    # Hash the native reader's bytes independently of the staged file readback.
    result = sha256(b"ABASE01\n")
    for ident, size in sorted(sizes.items()):
        if reader.size(ident) != size:
            raise ValueError("wrong source length")
        digest = sha256()
        with ((output / str(ident)).open("xb") if output else nullcontext()) as file:
            for offset in range(0, size, MAX_IO):
                count = min(MAX_IO, size - offset)
                data = reader.read(ident, offset, count)
                if len(data) != count:
                    raise OSError("short source read")
                digest.update(data)
                if file:
                    file.write(data)
            if file:
                file.flush()
                os.fsync(file.fileno())
        result.update(struct.pack("<IQ", ident, size))
        result.update(digest.digest())
    return result.digest()


def create(mirror, binary, exporter, source, destination, base, sizes, *, expected):
    """Require an exact published head and a private peer prepared by safe_replay."""
    apply._digest(expected)
    destination = _finished_path(destination)
    observed = mirror.load()
    if expected == apply.ZERO or observed[0] != expected:
        raise publish.Conflict("missing or stale checkpoint source")
    sequence, edits = _chain(mirror, expected, apply.ZERO, 0, base, sizes)
    source = Path(source)
    parent = destination.parent.resolve(strict=True)
    if any(source.samefile(item) for item in (parent, *parent.parents)):
        raise ValueError("checkpoint must be outside the source")
    destination = parent / destination.name
    with _directory(source, fcntl.LOCK_SH), _directory(parent, fcntl.LOCK_EX) as directory:
        # Compare ordered logical writes. Local batch boundaries and seals differ.
        end = (source / "layer.wal").lstat().st_size
        raw = _tool(exporter, source, "40", str(end), apply.ZERO.hex(), "1")
        _validate(raw, base, sizes, apply.ZERO, 1, edits)
        del raw, edits
        if set(os.listdir(source / "base")) != {str(i) for i in sizes}:
            raise ValueError("wrong source inventory")

        exists = os.path.lexists(destination)
        stage = destination if exists else Path(tempfile.mkdtemp(dir=parent, prefix=_STAGING))
        output = None if exists else stage / "base"
        if output:
            output.mkdir(mode=0o700)
        with Layer(binary, source, readonly=True) as reader:
            manifest = Manifest(base, expected, sequence, _image(reader, sizes, output))
        if output:
            with _directory(output) as fd:
                os.fsync(fd)
            with (stage / "checkpoint").open("xb") as file:
                file.write(manifest.encode())
                file.flush()
                os.fsync(file.fileno())
            with _directory(stage) as fd:
                os.fsync(fd)
        _verify_contents(exporter, stage, expected=manifest.digest)
        if mirror.load() != observed:
            raise publish.Conflict("checkpoint source advanced")
        if not exists:
            if os.path.lexists(destination):
                raise FileExistsError(destination)
            os.rename(stage, destination)
        os.fsync(directory)
        return manifest
