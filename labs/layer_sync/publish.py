"""Conditional S3 transport for immutable APACK01 layer edits.

Use a scoped boto3 client with SDK retries disabled. A warm append costs two
conditional PUTs and, without a SHA-256 receipt, one pack verification GET.
The receiver must check the base fingerprint and every edit against its actual
files before applying. Never exchange the device-bound WAL.
"""

from __future__ import annotations

import base64
import hashlib
import re
import secrets
import struct
from contextlib import closing
from time import sleep
from typing import NamedTuple

if __package__:
    from . import apply
else:
    import apply

ZERO = bytes(32)
INITIAL = (ZERO, None)
HEAD = "refs/layer"
MAX_PACK = 128 << 20
MAX_WAL = 128 << 20
HEADER = struct.Struct("<8s32s32sQQ")
EDIT = struct.Struct("<IIQ")


class Conflict(RuntimeError):
    """The previous head no longer names the current revision."""


def _digest(value):
    if type(value) is not bytes or len(value) != 32 or value == ZERO:
        raise ValueError("expected a nonzero SHA-256 digest")


def _etag(value):
    if (
        type(value) is not str
        or not 1 <= len(value) <= 1024
        or not re.fullmatch(r'"[!#-~]+"|[!#-~]+', value)
        or value == "*"
        or "," in value
        or value.startswith("W/")
    ):
        raise ValueError("invalid layer head ETag")
    return value


class _ChainLimit(ValueError):
    """A verified prefix plus the new suffix cannot fit a fresh receiver."""


class _Verified(NamedTuple):
    digest: bytes
    sequence: int
    edits: int
    encoded: int


def _inspect(data, expected=None, sizes=None):
    if type(data) is not bytes or not HEADER.size <= len(data) <= MAX_PACK:
        raise ValueError("invalid layer pack size")
    magic, base, parent, sequence, count = HEADER.unpack_from(data)
    if (
        magic != b"APACK01\n"
        or not sequence
        or (sequence == 1) != (parent == ZERO)
        or not 1 <= count <= apply.MAX_EDITS
    ):
        raise ValueError("invalid layer pack header")
    if expected is not None and base != expected:
        raise ValueError("wrong layer base fingerprint")
    pos = HEADER.size
    for _ in range(count):
        if pos + EDIT.size > len(data):
            raise ValueError("short edit header")
        ident, length, offset = EDIT.unpack_from(data, pos)
        pos += EDIT.size + length
        if (
            not 1 <= ident <= apply.MAX_ID
            or not 1 <= length <= apply.MAX_WRITE
            or offset + length >= 1 << 64
            or pos > len(data)
        ):
            raise ValueError("invalid layer edit")
        if sizes is not None:
            apply._range(offset, length, sizes.get(ident))
    if pos != len(data):
        raise ValueError("trailing layer bytes")
    return parent, sequence, count


def _metadata(response):
    meta = response.get("ResponseMetadata", {}) if isinstance(response, dict) else {}
    return meta if isinstance(meta, dict) else {}


def _status(exc):
    response = getattr(exc, "response", None)
    meta = _metadata(response)
    error = response.get("Error") if isinstance(response, dict) else None
    code = error.get("Code") if isinstance(error, dict) else None
    status = meta.get("HTTPStatusCode")
    if code in ("NoSuchKey", "NotFound", "404") and status in (None, 404):
        return 404
    if status is None:
        if code in ("PreconditionFailed", "412"):
            return 412
        if code in ("ConditionalRequestConflict", "409"):
            return 409
        if code == "429":
            return 429
    if status in (409, 412, 429):
        return status
    if (
        status in (408, 500, 502, 503, 504)
        or isinstance(exc, (ConnectionError, TimeoutError))
        or type(exc).__name__
        in {
            "ConnectTimeoutError",
            "ReadTimeoutError",
            "ConnectionClosedError",
            "EndpointConnectionError",
            "IncompleteReadError",
        }
    ):
        return 503
    if type(status) is int and 100 <= status <= 599:
        raise OSError(f"layer storage request failed (HTTP {status})") from None
    raise OSError("layer storage request failed") from None


def _backoff(exc, attempt):
    headers = _metadata(exc.response).get("HTTPHeaders", {})
    if not isinstance(headers, dict):
        raise OSError("invalid throttle response") from None
    delay = str(headers.get("retry-after", headers.get("Retry-After", "0")))
    if not re.fullmatch(r"[0-9]{1,3}", delay) or int(delay) > 5:
        raise OSError("layer throttle delay outside retry budget") from None
    sleep(max(2**attempt, int(delay)) + secrets.randbelow(250) / 1000)


class Mirror:
    """One bucket prefix. The only mutable object is its 32-byte layer head.

    To publish, supply a trusted ABASE01 digest and a matching file ID to
    length dictionary. Both are fixed for this mirror. Readers may omit them.
    Set request_sha256 only on endpoints accepting SHA-256 PUT headers.
    An absent receipt always requires a full readback before publication.
    """

    def __init__(self, client, bucket, prefix, *, base=None, sizes=None, request_sha256=False):
        if (
            type(bucket) is not str
            or type(prefix) is not str
            or len(bucket) > 63
            or len(prefix) + 72 > 1024
            or any(
                p in (".", "..") or not re.fullmatch(r"[A-Za-z0-9._-]+", p)
                for p in [bucket, *prefix.split("/")]
            )
        ):
            raise ValueError("invalid layer bucket or prefix")
        config = getattr(getattr(client, "meta", None), "config", None)
        retries = getattr(config, "retries", None)
        if isinstance(retries, dict) and retries.get("total_max_attempts") != 1:
            raise ValueError("configure SDK total_max_attempts=1 for conditional writes")
        if type(request_sha256) is not bool:
            raise ValueError("expected a boolean checksum option")
        if base is not None or sizes is not None:
            _digest(base)
            if type(sizes) is not dict or len(sizes) > apply.MAX_ID:
                raise ValueError("invalid base size table")
            sizes = sizes.copy()
            apply._base(base, sizes)
        self._base, self._sizes = base, sizes
        self.request_sha256 = request_sha256
        self.client, self.bucket, self.prefix = client, bucket, prefix
        self._observed = self._verified = None

    def _get(self, key, limit=MAX_PACK):
        cap = 32 if key == HEAD else MAX_PACK
        for attempt in range(3):
            try:
                obj = self.client.get_object(Bucket=self.bucket, Key=f"{self.prefix}/{key}")
                with closing(obj["Body"]) as stream:
                    n = obj.get("ContentLength")
                    if (
                        type(n) is not int
                        or not 0 < n <= cap
                        or "ContentRange" in obj
                        or _metadata(obj).get("HTTPStatusCode", 200) != 200
                    ):
                        raise ValueError("invalid object length")
                    if n > limit:
                        raise _ChainLimit("layer chain exceeds receiver budget")
                    data = stream.read(n + 1)
                    if type(data) is not bytes or len(data) != n:
                        raise ValueError("short layer object")
                    return data, obj.get("ETag")
            except _ChainLimit:
                raise
            except Exception as exc:  # noqa: BLE001 - sanitize opaque SDK and stream errors
                status = _status(exc)
                if status == 404:
                    raise FileNotFoundError("missing layer object") from None
                if status not in (429, 503) or attempt == 2:
                    raise OSError("layer read failed") from None
                if status == 429:
                    _backoff(exc, attempt)
                else:
                    sleep(0.02 * 2**attempt)

    def load(self) -> tuple[bytes, str | None]:
        """Get the raw digest and its matching ETag in one request."""
        try:
            digest, tag = self._get(HEAD)
        except FileNotFoundError:
            head = INITIAL
        else:
            _digest(digest)
            head = digest, _etag(tag)
        self._observed = head
        return head

    def _object(self, digest, limit):
        _digest(digest)
        data, _ = self._get("layers/" + digest.hex(), limit)
        if hashlib.sha256(data).digest() != digest:
            raise ValueError("corrupt layer object")
        return data

    def fetch(self, digest: bytes) -> bytes:
        """Verify one object by digest and framing before returning its bytes."""
        data = self._object(digest, MAX_PACK)
        _inspect(data)
        return data

    def _history(self, digest, parent, sequence, edits, encoded):
        # Only successful publication or an exact verified retry populates this
        # cache. load() alone cannot attest a parent or its cumulative size.
        known = self._verified
        if known and known.digest == digest:
            return known
        missing = sequence - 1
        while True:
            remaining = min(MAX_PACK, apply.MAX_BYTES) - encoded
            if (edits + missing > apply.MAX_EDITS
                    or missing * (HEADER.size + EDIT.size + 1) > remaining):
                raise _ChainLimit("layer chain exceeds receiver budget")
            if not missing:
                break
            if known and parent == known.digest:
                if known.sequence != missing:
                    raise ValueError("discontinuous layer history")
                edits += known.edits
                encoded += known.encoded
                missing = 0
            else:
                raw = self._object(parent, remaining)
                parent, number, count = _inspect(raw, self._base, self._sizes)
                if number != missing:
                    raise ValueError("discontinuous layer history")
                edits += count
                encoded += len(raw)
                missing -= 1
                del raw
        # ALOG/02 has a 40-byte prologue, 96-byte batches and 48-byte
        # records. Allow one durable replay batch per portable object.
        if 40 + encoded + sequence * (96 - HEADER.size) + edits * (48 - EDIT.size) > MAX_WAL:
            raise _ChainLimit("layer chain exceeds native WAL budget")
        return _Verified(digest, sequence, edits, encoded)

    def _put(self, key, data, digest, previous):
        tag = previous[1] if key == HEAD else None
        condition = {"IfMatch": tag} if tag else {"IfNoneMatch": "*"}
        checksum = base64.b64encode(digest).decode("ascii")
        if key != HEAD and self.request_sha256:
            # Supply the precomputed digest so the SDK needs no streaming trailer.
            condition.update(ChecksumAlgorithm="SHA256", ChecksumSHA256=checksum)
        for attempt in range(3):
            try:
                reply = self.client.put_object(
                    Bucket=self.bucket, Key=f"{self.prefix}/{key}", Body=data, **condition
                )
            except Exception as exc:  # noqa: BLE001 - SDK exception types are client-specific
                status = _status(exc)
                if status == 404:
                    raise OSError("missing layer storage target") from None
                if status == 429:
                    if attempt == 2:
                        raise OSError("layer storage throttled") from None
                    _backoff(exc, attempt)
                    continue
            else:
                if (
                    not isinstance(reply, dict)
                    or _metadata(reply).get("HTTPStatusCode", 200) != 200
                ):
                    raise OSError("invalid layer upload reply")
                status = 200
                if key == HEAD and reply.get("ETag") is not None:
                    return _etag(reply["ETag"])
                if key != HEAD and "ChecksumSHA256" in reply:
                    full = reply.get("ChecksumType", "FULL_OBJECT") == "FULL_OBJECT"
                    if not full or reply["ChecksumSHA256"] != checksum:
                        raise ValueError("layer pack checksum mismatch")
                    return None

            # Recover lost acknowledgments with a consistent read. Never
            # replace the caller's condition with a newly observed ETag.
            if key == HEAD:
                actual = self.load()
                if actual[0] == digest:
                    return actual[1]
                if actual != previous or status == 412:
                    raise Conflict("stale layer head")
            else:
                try:
                    self.fetch(digest)
                    return None
                except FileNotFoundError:
                    if status in (200, 412):
                        raise OSError("unverified layer upload") from None
            if status == 200 or attempt == 2:
                raise OSError("unconfirmed layer update")
            sleep(0.02 * 2**attempt)

    def publish(self, data: bytes, previous: tuple[bytes, str | None]) -> tuple[bytes, str]:
        """Verify history and immutable pack before a single conditional head change."""
        if self._sizes is None:
            raise ValueError("publication requires a trusted base digest and sizes")
        parent, sequence, count = _inspect(data, self._base, self._sizes)
        if type(previous) is not tuple or len(previous) != 2 or type(previous[0]) is not bytes:
            raise ValueError("invalid previous head")
        if previous[0] != ZERO or previous[1] is not None:
            _digest(previous[0])
            _etag(previous[1])
        if parent != previous[0]:
            raise Conflict("wrong layer parent")
        digest = hashlib.sha256(data).digest()
        # A caller cannot pair an old parent with a newer head's validator.
        if previous != self._observed and not (previous == INITIAL and self._observed is None):
            current = self.load()
            if current[0] == digest:
                self.fetch(digest)
                self._verified = self._history(digest, parent, sequence, count, len(data))
                return current
            if current != previous:
                raise Conflict("stale layer head")
        verified = self._history(digest, parent, sequence, count, len(data))
        self._put("layers/" + digest.hex(), data, digest, previous)
        tag = self._put(HEAD, digest, digest, previous)
        self._verified = verified
        self._observed = digest, tag
        return digest, tag
