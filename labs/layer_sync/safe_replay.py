"""Receive a verified APACK01 suffix in one native ALOG/02 transaction.

    receipt = receive(mirror, layer_bin, pack_bin, root, base, sizes, previous=receipt)

Start with None and an empty local layer. Retain the returned trusted receipt
per peer. It binds a portable revision to this peer's local seal. Supply the
immutable base fingerprint and sizes used by verify_chain. The native exporter
checks the actual base. Use a layer build with layer.init and session-wide
file identity checks so changes after fingerprinting invalidate staged writes.

By default every call hashes the full base. To reuse validated inventories,
pass fingerprint_cache=path to a dedicated existing private directory (0700)
outside the layer on the same filesystem. See pack.md. Trust the path and
contents, file identities and change times. Leave this off for metadata
rollback, untrusted storage or checks for silent corruption.

Use a private, stable root and immutable base. Only cooperating native writers
may access the WAL. A failed SYNC or lost receipt can leave a complete batch
or an invalid log. Reconcile before proceeding. Never reset the receipt to
bypass a disagreement. Interrupted writes before SYNC cannot flush via STOP.
"""

import errno
import os
from pathlib import Path
import stat
import subprocess
from typing import NamedTuple

from scripts.layer_client import Layer
from . import apply, publish


class Receipt(NamedTuple):
    digest: bytes
    sequence: int
    base: bytes
    seal: bytes
    records: int


def _wal_state(wal):
    # Native startup has verified the entire log and owns the root lock.
    fd = os.open(wal, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            raise ValueError("invalid local WAL")
        header = os.pread(fd, 40, 0)
        if len(header) != 40 or header[:8] != b"ALOG/02\n":
            raise ValueError("expected an ALOG/02 WAL")
        return header[8:], st.st_size
    finally:
        os.close(fd)


def receive(mirror, binary, exporter, root, base, sizes, previous=None, *,
            expected=None, fingerprint_cache=None) -> Receipt:
    """Verify one observed head, then append only if the peer still matches."""
    if previous is None:
        previous = Receipt(apply.ZERO, 0, base, apply.ZERO, 0)
    if not isinstance(previous, Receipt):
        raise ValueError("expected a local replay receipt")
    apply._digest(previous.seal)
    apply._digest(previous.base)
    if (previous.base != base or not apply._uint64(previous.sequence)
            or type(previous.records) is not int
            or not previous.sequence <= previous.records <= apply.MAX_EDITS
            or (previous.sequence == 0) != (previous.records == 0)
            or (previous.sequence == 0) != (previous.seal == apply.ZERO)):
        raise ValueError("receipt does not match the base or sequence")
    head, _ = mirror.load()
    if expected is not None:
        apply._digest(expected)
        if head != expected:
            raise publish.Conflict("unexpected remote head")

    def fetch(key):
        return mirror.fetch(bytes.fromhex(key.removeprefix("layers/")))

    sequence, edits = apply.verify_chain(
        fetch, head, previous.digest, previous.sequence, base, sizes
    )
    root = os.path.abspath(root)
    command = [os.path.abspath(exporter)]
    if fingerprint_cache is not None:
        if not os.fspath(fingerprint_cache):
            raise ValueError("empty fingerprint cache path")
        cache = Path(os.path.abspath(fingerprint_cache))
        if cache.resolve(strict=True).is_relative_to(Path(root).resolve(strict=True)):
            raise ValueError("fingerprint cache must be outside the layer")
        # Pass the original final component so the exporter enforces no-follow.
        command.extend(("--cache", cache))
    wal = Path(root) / "layer.wal"
    if previous.sequence:
        wal.lstat()  # Do not initialize a missing, previously acknowledged log.
    with Layer(binary, root) as local:
        # The constructor only starts the process. A no-op SYNC waits for
        # successful startup and acquisition of its lifetime writer lock.
        local.sync()
        old, length = _wal_state(wal)
        if old != previous.seal:
            raise publish.Conflict("local WAL diverged from the last receipt")
        # ALOG/02 adds a 64-byte header, a 32-byte seal and 48 bytes per
        # edit. A valid portable suffix can still exceed the local limits.
        records = previous.records + len(edits)
        if edits:
            length += 64 + 32 + sum(48 + len(body) for _, _, body in edits)
        if records > apply.MAX_EDITS or length > apply.MAX_BYTES:
            raise OSError(errno.ENOSPC, "verified suffix exceeds local WAL capacity")
        # Pin touched files before hashing. A first observation after hashing
        # could silently bind a write to a different, same-sized base file.
        pending = apply._preflight(local, edits)
        actual = subprocess.check_output([*command, "fingerprint", root], env={}, timeout=120)
        if actual != base.hex().encode() + b"\n":
            raise publish.Conflict("local base fingerprint changed")
        if not edits:
            return previous
        apply._write_batch(local, pending)
        seal, end = _wal_state(wal)
        if end != length or seal in (apply.ZERO, previous.seal):
            raise OSError("unconfirmed local WAL change")
    return Receipt(head, sequence, base, seal, records)
