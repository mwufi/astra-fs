"""Verify portable APACK01 edits before replaying them into a private native Layer."""

from collections.abc import Callable, Iterable
import hashlib
import struct

ZERO = bytes(32)
MAX_BYTES = 128 << 20
MAX_EDITS = 65_536
MAX_WRITE = 4 << 20
MAX_ID = 1_000_000
_HEADER = struct.Struct("<8s32s32sQQ")
_EDIT = struct.Struct("<IIQ")
Edit = tuple[int, int, bytes]


def _digest(value):
    if type(value) is not bytes or len(value) != 32:
        raise ValueError("expected a 32-byte digest")


def _uint64(value):
    return type(value) is int and 0 <= value < 1 << 64


def _file_id(value):
    return type(value) is int and 1 <= value <= MAX_ID


def _base(base, sizes):
    _digest(base)
    if not isinstance(sizes, dict) or len(sizes) > MAX_ID or any(
        not _file_id(fid) or not _uint64(n) for fid, n in sizes.items()
    ):
        raise ValueError("invalid base size table")


def _range(offset, length, size):
    if (not _uint64(size) or not _uint64(offset)
            or not 1 <= length <= MAX_WRITE or length > size - offset):
        raise ValueError("write outside base file or layer limits")


def _parse(data, expect, base, sizes, remaining, slots):
    if type(data) is not bytes or not _HEADER.size <= len(data) <= remaining:
        raise ValueError("invalid layer object length")
    if hashlib.sha256(data).digest() != expect:
        raise ValueError("layer object digest mismatch")
    magic, fingerprint, parent, seq, count = _HEADER.unpack_from(data)
    if magic != b"APACK01\n" or fingerprint != base:
        raise ValueError("wrong layer format or base fingerprint")
    if seq == 0 or (seq == 1) != (parent == ZERO):
        raise ValueError("invalid initial layer sequence or parent")
    if not 1 <= count <= slots:
        raise ValueError("invalid layer write count")

    pos = _HEADER.size
    edits = []
    for _ in range(count):
        if len(data) - pos < _EDIT.size:
            raise ValueError("truncated edit header")
        fid, length, offset = _EDIT.unpack_from(data, pos)
        pos += _EDIT.size
        _range(offset, length, sizes.get(fid))
        if length > len(data) - pos:
            raise ValueError("truncated edit bytes")
        edits.append((fid, offset, data[pos:pos + length]))
        pos += length
    if pos != len(data):
        raise ValueError("trailing layer object bytes")
    return parent, seq, edits


def parse_pack(data: bytes, expect: bytes, base: bytes, sizes: dict[int, int]) -> tuple[bytes, int, list[Edit]]:
    """Return (parent digest, sequence, ordered logical edits) for one verified object."""
    _digest(expect)
    _base(base, sizes)
    return _parse(data, expect, base, sizes, MAX_BYTES, MAX_EDITS)


def verify_chain(fetch: Callable[[str], bytes], head: bytes, anchor: bytes, seq: int,
                 base: bytes, sizes: dict[int, int]) -> tuple[int, list[Edit]]:
    """Fetch immutable layers/<hex> keys backward to a trusted (anchor, seq).

    The caller provides the trusted fingerprint and sizes, and bounds each
    fetch to MAX_BYTES. The same byte and edit budgets apply to the whole
    suffix. An exact retry does no I/O. Nothing is replayed during verification.
    """
    _digest(head)
    _digest(anchor)
    _base(base, sizes)
    if not _uint64(seq) or (seq == 0) != (anchor == ZERO):
        raise ValueError("invalid layer anchor")
    remaining, slots = MAX_BYTES, MAX_EDITS
    batches = []
    head_seq = seq
    cursor = head
    while cursor != anchor:
        if cursor == ZERO or slots == 0 or remaining < _HEADER.size:
            raise ValueError("layer chain cannot reach anchor within limits")
        data = fetch("layers/" + cursor.hex())
        parent, number, edits = _parse(data, cursor, base, sizes, remaining, slots)
        remaining -= len(data)
        del data
        slots -= len(edits)
        if not batches:
            head_seq = number
        if number <= seq or number != head_seq - len(batches):
            raise ValueError("stale or discontinuous layer chain")
        # Every missing ancestor must fit at least one nonempty edit.
        missing = number - seq - 1
        if missing > slots or missing * (_HEADER.size + _EDIT.size + 1) > remaining:
            raise ValueError("layer chain exceeds receiver budget")
        if (parent == anchor) != (number == seq + 1):
            raise ValueError("layer does not descend from anchor")
        batches.append(edits)
        cursor = parent
    # Reverse pack traversal only. Overlapping writes within a pack stay ordered.
    return head_seq, [edit for batch in reversed(batches) for edit in batch]


def apply_edits(client, edits: Iterable[Edit]) -> None:
    """Preflight all local ranges, then write in order and sync once.

    Use a dedicated Layer with no pending writes. Abort its native session
    on failure so context exit cannot flush a prefix via STOP. An interrupted
    SYNC has an uncertain outcome. Use safe_replay.receive for remote updates.
    """
    _write_batch(client, _preflight(client, edits))


def _preflight(client, edits):
    # STAT pins each observed identity for the lifetime of this native session.
    pending, sizes = [], {}
    remaining = MAX_BYTES
    for fid, offset, body in edits:
        if not _file_id(fid) or type(body) is not bytes:
            raise ValueError("invalid layer edit")
        if len(pending) >= MAX_EDITS or len(body) > remaining:
            raise ValueError("too many layer edits or bytes")
        if fid not in sizes:
            sizes[fid] = client.size(fid)
        _range(offset, len(body), sizes[fid])
        pending.append((fid, offset, body))
        remaining -= len(body)
    return pending


def _write_batch(client, pending):
    if not pending:
        return
    dispose = getattr(client, "_dispose", None)
    try:
        for fid, offset, body in pending:
            if client.write(fid, offset, body) != len(body):
                raise OSError("short layer write")
        client.sync()
    except BaseException:
        # The driver aborts failed pipe calls itself. Also handle interruption
        # between calls, short writes and errors raised outside the pipe.
        if dispose is not None:
            dispose()
        raise
