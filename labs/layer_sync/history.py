"""Optional immutable names for verified APACK01 heads. No local WAL access."""

from contextlib import closing
import re
from typing import NamedTuple

if __package__:
    from . import apply, publish
else:
    import apply
    import publish


class Snapshot(NamedTuple):
    digest: bytes
    sequence: int
    edits: list[apply.Edit]


def _key(mirror, name):
    if type(name) is not str or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", name):
        raise ValueError("invalid snapshot name")
    return f"{mirror.prefix}/pins/{name}"


def _digest(value):
    if type(value) is not bytes or len(value) != 32 or value == apply.ZERO:
        raise ValueError("invalid snapshot digest")
    return value


def _read(mirror, key):
    # Mirror's pack reader allows 128 MiB. A name is exactly one raw digest.
    try:
        obj = mirror.client.get_object(Bucket=mirror.bucket, Key=key)
    except Exception as exc:
        if publish._status(exc) == 404:
            raise FileNotFoundError("snapshot not found") from None
        raise OSError("snapshot lookup failed") from None
    try:
        with closing(obj["Body"]) as stream:
            n = obj.get("ContentLength")
            valid = (type(n) is int and n == 32 and "ContentRange" not in obj
                     and publish._metadata(obj).get("HTTPStatusCode", 200) == 200)
            data = stream.read(33) if valid else None
    except Exception:
        raise OSError("snapshot read failed") from None
    return _digest(data)


def _verify(mirror, digest, base, sizes):
    def fetch(key):
        return mirror.fetch(bytes.fromhex(key.removeprefix("layers/")))

    sequence, edits = apply.verify_chain(fetch, digest, apply.ZERO, 0, base, sizes)
    return Snapshot(digest, sequence, edits)


def resolve(mirror, name, base, sizes, *, expected=None) -> Snapshot:
    """Verify the named chain from the base, independently of the live head."""
    digest = _read(mirror, _key(mirror, name))
    if expected is not None and digest != _digest(expected):
        raise publish.Conflict("snapshot names a different revision")
    return _verify(mirror, digest, base, sizes)


def pin(mirror, name, base, sizes, *, expected=None) -> bytes:
    """Name the head observed by load(). Supply its digest for an exact retry."""
    key = _key(mirror, name)
    if expected is not None:
        _digest(expected)
    digest, _ = mirror.load()
    if expected is not None and expected != digest:
        # A moving head must never turn a retry into a pin of a later revision.
        try:
            saved = _read(mirror, key)
        except FileNotFoundError:
            raise publish.Conflict("snapshot head advanced") from None
        if saved != expected:
            raise publish.Conflict("snapshot names a different revision")
        return _verify(mirror, saved, base, sizes).digest
    if digest == apply.ZERO:
        raise FileNotFoundError("no published layer")
    _verify(mirror, _digest(digest), base, sizes)
    try:
        mirror.client.put_object(Bucket=mirror.bucket, Key=key, Body=digest, IfNoneMatch="*")
    except Exception as exc:
        if publish._status(exc) not in (409, 412, 503):
            raise OSError("snapshot creation failed") from None
    # A successful PUT, a lost reply and a conditional conflict all require
    # the same evidence. Never issue a second PUT or change the condition.
    try:
        saved = _read(mirror, key)
    except FileNotFoundError:
        raise OSError("snapshot creation unconfirmed") from None
    if saved != digest:
        raise publish.Conflict("snapshot names a different revision")
    return digest
