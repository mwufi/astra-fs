"""Generate a native v1 publication trace outside the timed runs."""

import json
import random
import struct
import subprocess
import zlib
from pathlib import Path

SIZE = 64 << 20
BLOCK = 4096


def _native(drift, store, *args):
    proc = subprocess.run(
        [drift, "--store", store, "--stats", *args],
        env={}, capture_output=True, text=True,
    )
    if proc.returncode:
        raise RuntimeError(f"{args[0]} failed: {proc.stderr}")
    return proc.stdout.strip(), json.loads(proc.stderr)


def _key(kind, digest):
    return f"{kind}/{digest[:2]}/{digest}"


def _objects(source, head, parent, seen):
    commit = _key("commits", head)
    desc = json.loads((source / commit).read_bytes())
    if desc["parents"] != ([parent] if parent else []) or len(desc["pages"]) != 1:
        raise ValueError("expected one page and a linear history")
    page = _key("pages", desc["pages"][0][1])
    rows = dict(json.loads(zlib.decompress((source / page).read_bytes())))
    # The seed's first occurrence of each pack follows the native packer order.
    keys = []
    for chunk in rows["asset"]["chunks"]:
        pack = _key("packs", chunk[2])
        if pack not in seen:
            seen.add(pack)
            keys.append(pack)
    return [*keys, page, commit]


def generate(drift: Path, root: Path, count: int) -> None:
    if not 1 <= count <= 512:
        raise ValueError("expected 1 to 512 edits")
    source = root / "source"
    tree = root / "tree"
    tree.mkdir()
    rng = random.Random(1234)
    image = bytearray(rng.randbytes(SIZE))
    (tree / "asset").write_bytes(image)
    manifest = root / "patch"
    seen = set()
    head = ""
    with (root / "plan").open("x", encoding="ascii") as plan:
        for step in range(count + 1):
            parent = head
            if not step:
                head, stats = _native(drift, source, "push", tree)
            else:
                offset = (step - 1) * (SIZE // BLOCK) // count * BLOCK
                data = rng.randbytes(BLOCK)
                image[offset:offset + BLOCK] = data
                manifest.write_bytes(
                    b"PATCH/1\n" + struct.pack("<QQQQQ", SIZE, SIZE, 1, offset, BLOCK) + data
                )
                raw, stats = _native(drift, source, "patch", "--base", parent, "asset", manifest)
                patch = json.loads(raw)
                head = patch["commit"]
            keys = _objects(source, head, parent, seen)
            sizes = [(source / key).stat().st_size for key in keys]
            if stats["puts"] != len(keys) + 1 or stats["put_bytes"] != sum(sizes) + 64:
                raise ValueError(f"native publication stats disagree at step {step}")
            if step and (len(keys) != 3 or patch["patch_pack_puts"] != 1
                         or patch["patch_write_bytes"] != sizes[0]):
                raise ValueError(f"expected one fresh pack at step {step}")
            print(*keys, file=plan)

    _native(drift, source, "verify", "main", "--history")
    checkout = root / "checkout"
    pin, _ = _native(drift, source, "checkout", "main", checkout)
    if pin != head or (checkout / "asset").read_bytes() != image:
        raise ValueError("native checkout disagrees with expected edits")


def verify(drift: Path, root: Path, target: Path) -> None:
    """Check the measured v1 history and ref against the trace."""
    source = root / "source"
    for path in source.rglob("*"):
        if path.is_file() and path.read_bytes() != (target / path.relative_to(source)).read_bytes():
            raise ValueError(f"publication differs for {path.relative_to(source)}")
    _native(drift, target, "verify", "main")
