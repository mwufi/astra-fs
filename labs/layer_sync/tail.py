"""Isolated prototype. A single conditional object holds one growing APACK01."""

from contextlib import closing
from hashlib import sha256
from typing import NamedTuple

if __package__:
    from . import apply, publish
else:
    import apply
    import publish


KEY = "refs/tail"
MAGIC = b"ATAIL01\n"
LIMIT = 64 << 10  # Entire object, including flag and trailing SHA-256.
MAX_DATA = LIMIT - len(MAGIC) - 1 - 32
START = publish.HEADER.size
MIN_PACK = START + publish.EDIT.size + 1


class Anchor(NamedTuple):
    digest: bytes = apply.ZERO
    sequence: int = 0
    size: int = 0
    edits: int = 0


class Head(NamedTuple):
    anchor: Anchor
    data: bytes = b""
    sealed: bool = False
    tag: str | None = None

    @property
    def digest(self):
        return sha256(self.data).digest() if self.data else self.anchor.digest

    def promoted(self):
        count = publish.HEADER.unpack_from(self.data)[4]
        return Anchor(self.digest, self.anchor.sequence + 1,
                      self.anchor.size + len(self.data), self.anchor.edits + count)


def _encode(head):
    body = MAGIC + bytes([head.sealed]) + head.data
    return body + sha256(body).digest()


def _remaining(size, edits, sequence):
    # Same fresh ALOG/02 replay as Mirror._history, one batch per final APACK.
    framing = 40 + sequence * (96 - START) + edits * (48 - publish.EDIT.size)
    available = min(publish.MAX_PACK, apply.MAX_BYTES, publish.MAX_WAL - framing) - size
    if edits > apply.MAX_EDITS or available < 0:
        raise ValueError("tail exceeds replay budget")
    return available


def _check(data, anchor, parsed):
    parent, sequence, count = parsed
    if parent != anchor.digest or sequence != anchor.sequence + 1:
        raise publish.Conflict("wrong tail predecessor")
    _remaining(anchor.size + len(data), anchor.edits + count, sequence)


def _extends(previous, data, sealed):
    # Only the write count may change in the header of a growing pack.
    if previous.sealed and (not sealed or previous.data != data):
        raise publish.Conflict("sealed tail changed")
    if previous.data and not data.startswith(previous.data[START:], START):
        raise publish.Conflict("tail dropped prior edits")


class Tail:
    """One observer per writer or reader. Legacy writers must be retired first."""

    def __init__(self, mirror, base, sizes):
        apply._base(base, sizes)
        if type(sizes) is not dict or (base, sizes) != (mirror._base, mirror._sizes):
            raise ValueError("tail requires a mirror bound to the same base and sizes")
        self.mirror = mirror
        self._key = dict(Bucket=mirror.bucket, Key=f"{mirror.prefix}/{KEY}")
        self._seen = self._flushed = None

    def _inspect(self, data):
        return publish._inspect(data, self.mirror._base, self.mirror._sizes)

    def _anchor(self, digest, pending=0, count=0, expected=None):
        old = self._seen or Head(Anchor())
        anchor = old.anchor
        if old == self._flushed and old.data and digest == old.digest:
            anchor = old.promoted()
        cursor = digest
        size, edits, sequence = anchor.size, anchor.edits, anchor.sequence
        while cursor != anchor.digest:
            # Reserve the pending tail, trusted prefix, and at least one edit
            # per missing pack before allowing even the oldest body to be read.
            missing = 1 if expected is None else expected - anchor.sequence
            if cursor == apply.ZERO or missing < 1:
                raise ValueError("tail does not descend from observed anchor")
            limit = _remaining(size + pending, edits + count + missing,
                               sequence + missing + bool(pending))
            if limit < missing * MIN_PACK:
                raise ValueError("tail ancestors exceed replay budget")
            raw = self.mirror._object(cursor, limit - (missing - 1) * MIN_PACK)
            cursor, number, n = self._inspect(raw)
            if expected is not None and number != expected:
                raise ValueError("discontinuous tail history")
            if (cursor == anchor.digest) != (number == anchor.sequence + 1):
                raise ValueError("wrong tail ancestor")
            if cursor == anchor.digest:
                _extends(old, raw, True)
            size += len(raw)
            edits += n
            sequence += 1
            expected = number - 1
            del raw
        _remaining(size + pending, edits + count, sequence + bool(pending))
        return Anchor(digest, sequence, size, edits)

    def _read(self):
        try:
            obj = self.mirror.client.get_object(**self._key)
        except Exception as exc:
            if publish._status(exc) != 404:
                raise OSError("tail GET failed") from None
            if self._seen and self._seen.data:
                raise publish.Conflict("tail disappeared") from None
            return Head(self._anchor(self.mirror.load()[0]))
        try:
            with closing(obj["Body"]) as stream:
                n = obj.get("ContentLength")
                if (type(n) is not int or not 41 + START < n <= LIMIT or "ContentRange" in obj
                        or publish._metadata(obj).get("HTTPStatusCode", 200) != 200):
                    raise ValueError
                raw = stream.read(n + 1)
        except Exception:
            raise OSError("invalid tail response") from None
        if (type(raw) is not bytes or len(raw) != n or raw[:8] != MAGIC or raw[8] > 1
                or sha256(raw[:-32]).digest() != raw[-32:]):
            raise ValueError("corrupt tail")
        tag = publish._etag(obj.get("ETag"))
        data, sealed = raw[9:-32], bool(raw[8])
        # Check framing, base and local ranges before following any remote link.
        parsed = self._inspect(data)
        parent, number, count = parsed
        anchor = self._anchor(parent, len(data), count, number - 1)
        _check(data, anchor, parsed)
        if self._seen and self._seen.anchor == anchor:
            _extends(self._seen, data, sealed)
        return Head(anchor, data, sealed, tag)

    def load(self):
        """Verify the cumulative pack and any unseen immutable ancestors."""
        self._seen = self._read()
        return self._seen

    def _cas(self, previous, candidate):
        condition = {"IfMatch": previous.tag} if previous.tag else {"IfNoneMatch": "*"}
        body = _encode(candidate)
        for attempt in range(3):
            try:
                reply = self.mirror.client.put_object(**self._key, Body=body, **condition)
            except Exception as exc:
                status = publish._status(exc)
                if status == 429 and attempt < 2:
                    publish._backoff(exc, attempt)
                    continue
                if status not in (409, 412, 503):
                    raise OSError("tail PUT rejected") from None
            else:
                status = 200
                if (isinstance(reply, dict) and reply.get("ETag") is not None
                        and publish._metadata(reply).get("HTTPStatusCode", 200) == 200):
                    self._seen = candidate._replace(tag=publish._etag(reply["ETag"]))
                    return self._seen
            # A lost response may hide success. Never adopt another writer's ETag.
            actual = self.load()
            if actual._replace(tag=None) == candidate:
                return actual
            if actual != previous or status == 412:
                raise publish.Conflict("tail changed")
            if status == 200 or attempt == 2:
                raise OSError("unconfirmed tail PUT")

    def _expect(self, previous, data=None):
        if type(previous) is not Head:
            raise ValueError("expected a tail observation")
        sealed = data is None
        if sealed:
            data = previous.data
        # Trust only our own observation. Re-read exact retries and foreign pairs.
        if previous is not self._seen or (not sealed and data == previous.data):
            actual = self.load()
            if actual.data == data and actual.sealed == sealed:
                return actual
            if actual != previous:
                raise publish.Conflict("stale tail")
        return None

    def save(self, data, previous):
        """Accept a cumulative export from the last flush boundary through this save."""
        if type(data) is not bytes or not data or len(data) > MAX_DATA:
            raise ValueError("expected a bounded APACK01")
        retry = self._expect(previous, data)
        if retry:
            return retry
        if previous.sealed:
            if previous != self._flushed:
                raise publish.Conflict("finish the sealed flush before saving")
            anchor = previous.promoted()
        else:
            anchor = previous.anchor
            _extends(previous, data, False)
        _check(data, anchor, self._inspect(data))
        return self._cas(previous, Head(anchor, data))

    def flush(self, previous):
        """Fence writers, then promote exactly this pack through the existing mirror."""
        head = self._expect(previous) or previous
        if not head.data:
            raise ValueError("nothing to flush")
        _check(head.data, head.anchor, self._inspect(head.data))
        if not head.sealed:
            head = self._cas(head, head._replace(sealed=True, tag=None))
        current = self.mirror.load()
        if current[0] == head.digest:
            if self.mirror.fetch(head.digest) != head.data:
                raise ValueError("wrong promoted pack")
        elif current[0] == head.anchor.digest:
            self.mirror.publish(head.data, current)
        else:
            raise publish.Conflict("legacy head diverged")
        self._flushed = head
        return head
