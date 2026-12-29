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


def _check(data, anchor, parsed):
    parent, sequence, edits = parsed
    if parent != anchor.digest or sequence != anchor.sequence + 1:
        raise publish.Conflict("wrong tail predecessor")
    if anchor.edits + len(edits) > apply.MAX_EDITS or anchor.size + len(data) > apply.MAX_BYTES:
        raise ValueError("tail exceeds snapshot budget")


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
        self.mirror, self.base, self.sizes = mirror, base, sizes.copy()
        self._key = dict(Bucket=mirror.bucket, Key=f"{mirror.prefix}/{KEY}")
        self._seen = self._flushed = None

    def _anchor(self, digest):
        old = self._seen or Head(Anchor())
        anchor = old.anchor
        if digest == anchor.digest:
            return anchor
        if old == self._flushed and old.data and digest == old.digest:
            return old.promoted()
        size = anchor.size

        def fetch(key):
            nonlocal size
            data = self.mirror.fetch(bytes.fromhex(key.removeprefix("layers/")))
            size += len(data)
            if size > apply.MAX_BYTES:
                raise ValueError("tail ancestors exceed snapshot budget")
            if data[40:72] == anchor.digest:
                _extends(old, data, True)
            return data

        sequence, edits = apply.verify_chain(
            fetch, digest, anchor.digest, anchor.sequence, self.base, self.sizes
        )
        return Anchor(digest, sequence, size, anchor.edits + len(edits))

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
        parsed = apply.parse_pack(data, sha256(data).digest(), self.base, self.sizes)
        anchor = self._anchor(parsed[0])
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
        _check(data, anchor, apply.parse_pack(data, sha256(data).digest(), self.base, self.sizes))
        return self._cas(previous, Head(anchor, data))

    def flush(self, previous):
        """Fence writers, then promote exactly this pack through the existing mirror."""
        head = self._expect(previous) or previous
        if not head.data:
            raise ValueError("nothing to flush")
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
