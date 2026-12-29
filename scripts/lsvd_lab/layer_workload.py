"""Deterministic balanced cohorts for four local FUSE completion contracts."""

import hashlib
import random

from workload import COUNT, SEED, SIZE, digest, initial, writes

ENGINES = ("v1_local", "layer", "lsvd", "v1_publish")
ROUNDS = 8
SINGLES = 32
MODES = ("write", "syncfs_only", "fsync", "fdatasync", "dsync", "sync", "close", "fsync_syncfs")
BARRIERS = MODES[2:]


def cases():
    # v1 publication is an extra operation in the measurement adapter. The
    # ordinary handle contract belongs to v1_local, which has its own matrix.
    for engine in ENGINES:
        for mode in ("fsync", "fsync_syncfs") if engine == "v1_publish" else MODES:
            yield engine, mode


def orders(count):
    """One Williams square per four rounds, permuted at each boundary."""
    if count % 4:
        raise ValueError("incomplete balanced cohort")
    rng = random.Random(SEED)
    for _ in range(count // 4):
        labels, starts = list(ENGINES), list(range(4))
        rng.shuffle(labels)
        rng.shuffle(starts)
        for head in starts:
            yield tuple(labels[(head + shift) % 4] for shift in (0, 1, 3, 2))


def singles():
    for name, _, edits in writes(SEED):
        if name.startswith("spread_"):
            yield from edits[:SINGLES]


def batches(seed):
    """Spread edits, then eight more overwrites at each of 16 of those addresses."""
    spread = list(writes(seed))[:2]
    yield from spread
    for _, width, original in spread:
        name = f"overwrite_{width}"
        points = [p for p, _ in original[:16]] * (COUNT // 16)
        random.Random(seed + width).shuffle(points)
        yield (
            name,
            width,
            [
                (p, hashlib.shake_256(f"{seed}/{name}/{i}".encode()).digest(width))
                for i, p in enumerate(points)
            ],
        )


def completed(image, edits):
    for offset, body in edits:
        image[offset : offset + len(body)] = body
    return digest(image)


def crash_edit():
    return SIZE - 8192, hashlib.shake_256(b"layer/crash/v1").digest(4096)


def crash_checks():
    image = bytearray(initial())
    return {"old": digest(image), "new": completed(image, [crash_edit()])}
