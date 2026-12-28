"""DriftFS v1 streaming, normalized Gear chunking.

This is a FastCDC-inspired format, not a claim of wire compatibility with
another implementation. See Xia et al., USENIX ATC '16, §4:
https://www.usenix.org/conference/atc16/technical-sessions/presentation/xia

The v1 boundary rule is independent of input buffering and CPU byte order.
At the start of each chunk, set h = 0 and skip the first 262143 bytes.
Starting with byte 262144 (one-based), for each byte b:
    gear[b] = little-endian uint64(SHA256(b"driftfs/gear/v1" + byte(b))[:8])
    h = (2*h + gear[b]) modulo 2**64
Cut AFTER the current byte if the top 22 bits of h are zero through byte
2097152 inclusive, or its top 19 bits are zero thereafter. Cut unconditionally
at 16777216 bytes. Emit a nonempty remainder at EOF.

The two probabilities give a mean close to 2 MiB for random inputs. Repeated
bytes can reach the hard maximum. The Gear hash only selects boundaries;
chunk identity must be computed separately from the actual bytes.
"""

from __future__ import annotations

from collections.abc import Iterator
from hashlib import sha256
from typing import BinaryIO

MIN_SIZE = 256 << 10
TARGET_SIZE = 2 << 20
MAX_SIZE = 16 << 20
_READ_SIZE = 1 << 20
_WORD = (1 << 64) - 1
_EARLY = ((1 << 22) - 1) << 42
_LATE = ((1 << 19) - 1) << 45
_GEAR = tuple(
    int.from_bytes(sha256(b"driftfs/gear/v1" + bytes([b])).digest()[:8], "little")
    for b in range(256)
)


def _scan_python(data: bytes, start: int, stop: int, h: int, mask: int) -> tuple[int, int]:
    """Return the exclusive cut index (zero for no cut) and the new state."""
    gear, word = _GEAR, _WORD
    for i in range(start, stop):
        h = ((h << 1) + gear[data[i]]) & word
        if not h & mask:
            return i + 1, h
    return 0, h


try:
    from ._gear import scan as _native
except ImportError:
    _scan = _scan_python
else:
    import struct

    # This in-process exchange uses native order, unlike the table seed above.
    _TABLE = struct.pack("=256Q", *_GEAR)

    def _scan(data: bytes, start: int, stop: int, h: int, mask: int) -> tuple[int, int]:
        return _native(data, start, stop, h, mask, _TABLE)


def chunks(stream: BinaryIO) -> Iterator[bytes]:
    """Yield chunks from a blocking binary stream without seeking or closing it."""
    pending = bytearray()
    h = 0
    while True:
        data = stream.read(_READ_SIZE)
        if data is None:
            raise BlockingIOError("chunker needs a blocking binary stream")
        if not data:
            if pending:
                yield bytes(pending)
            return
        if not isinstance(data, bytes):
            data = bytes(data)
        pos = 0
        while pos < len(data):
            n = len(pending)
            limit, mask = (TARGET_SIZE, _EARLY) if n < TARGET_SIZE else (MAX_SIZE, _LATE)
            stop = min(len(data), pos + limit - n)
            start = pos + max(0, MIN_SIZE - 1 - n)
            cut = 0
            if start < stop:
                cut, h = _scan(data, start, stop, h, mask)
            end = cut or stop
            pending.extend(memoryview(data)[pos:end])
            pos = end
            if cut or len(pending) == MAX_SIZE:
                yield bytes(pending)
                pending.clear()
                h = 0
