"""Generate the same bounded, aligned direct-I/O workload for both engines."""

import hashlib
import random
from itertools import permutations
from math import ceil

PAGE = 128 << 10
COUNT = 128
SIZE = PAGE * COUNT * 4
SEED = 4531
BLOCKS = (4096, 16384)


def initial():
    return hashlib.shake_256(b"astra-lsvd/v1").digest(SIZE)


def order(labels, rounds):
    """Balance position and predecessor when comparing three engines."""
    choices = list(permutations(labels))
    return [choices[i % len(choices)] for i in range(rounds)]


def offsets(seed, region, block):
    # A different aligned address within each page, then a random permutation.
    rng = random.Random(seed + region)
    points = [
        PAGE * (region * COUNT + index) + rng.randrange(PAGE // block) * block
        for index in range(COUNT)
    ]
    rng.shuffle(points)
    return points


def reads(seed):
    for region, block in enumerate(BLOCKS):
        points = offsets(seed, region, block)
        for cache in ("first", "repeat"):
            yield f"{cache}_{block}", block, points


def writes(seed):
    for region, block, kind in ((2, 4096, "spread"), (3, 16384, "spread"), (0, 4096, "hot")):
        points = offsets(seed, region, block) if region else [0] * COUNT
        name = f"{kind}_{block}"
        data = [
            hashlib.shake_256(f"{seed}/{name}/{i}".encode()).digest(block) for i in range(COUNT)
        ]
        yield name, block, list(zip(points, data, strict=True))


def digest(data):
    return hashlib.sha256(data).hexdigest()


def expected(seed):
    data = bytearray(initial())
    checks = {}
    for name, _, ops in writes(seed):
        for offset, body in ops:
            data[offset:offset + len(body)] = body
        checks[name] = digest(data)
    return checks


def metrics(latencies_ns, elapsed_ns, size):
    times = sorted(latencies_ns)
    if len(times) != COUNT or times[0] <= 0 or elapsed_ns < sum(times):
        raise ValueError("incomplete or invalid measurements")
    return {
        "operations": len(times), "block_bytes": size, "wall_ns": elapsed_ns,
        "p50_ns": times[ceil(len(times) * .50) - 1],
        "p95_ns": times[ceil(len(times) * .95) - 1],
        "p99_ns": times[ceil(len(times) * .99) - 1],
    }
