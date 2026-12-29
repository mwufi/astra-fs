"""Three matched single-edit arms. The only timed barrier is file fsync."""

import contextlib
import itertools
import json
import os
import random
import stat
import time
import tempfile
from pathlib import Path
from time import monotonic_ns as clock
from unittest.mock import patch

import layer_guest as lab
from probes import require
from workload import SEED, writes

ARMS = ("layer", "lsvd", "lsvd_durable")
SAMPLES = 72


def operations():
    rng = random.Random(48127)
    for _, width, edits in list(writes(SEED))[:2]:
        for i in range(0, SAMPLES, 6):
            orders = list(itertools.permutations(ARMS))
            rng.shuffle(orders)
            for order, (offset, data) in zip(orders, edits[i : i + 6], strict=True):
                yield order, offset, data


def sync_seed(path):
    if path.is_dir():
        for item in path.iterdir():
            sync_seed(item)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def snapshot(directory):
    items = {}
    with os.scandir(directory) as entries:
        for entry in entries:
            info = entry.stat(follow_symlinks=False)
            require(stat.S_ISREG(info.st_mode), "non-regular object")
            items[entry.name] = (info.st_ino, info.st_size, info.st_ctime_ns, info.st_mtime_ns)
    return items


def identity(home):
    root = home / "objects"
    return [
        (p.stat().st_dev, p.stat().st_ino)
        for p in (root, root / "base", root / "base/1", root / "layer.wal", root / "layer.init")
    ]


def timed(fd, offset, body, epoch):
    start = clock()
    written = os.pwrite(fd, body, offset)
    accepted = clock()
    if written != len(body):
        raise OSError("short pwrite")
    os.fsync(fd)
    end = clock()
    return dict(
        start_ns=start - epoch, write_ns=accepted - start, fsync_ns=end - accepted, total_ns=end - start
    )


def run(folder):
    homes = {key: folder / str(i) for i, key in enumerate(ARMS)}
    handles = {}
    image = bytearray(lab.initial())
    checks = {key: [] for key in ARMS}
    rows = {key: [] for key in ARMS}
    groups = []
    with contextlib.ExitStack() as stack:
        for name, home in homes.items():
            home.mkdir(mode=0o700)
            engine = name.split("_")[0]
            if name == "lsvd_durable":
                args = lab.command("serve", engine, home)
                args[2] = lab.HERE / "stable.py"
                with patch.object(lab, "command", return_value=args):
                    stack.enter_context(lab.writer(engine, folder, home))
            else:
                stack.enter_context(lab.writer(engine, folder, home))
            handles[name] = lab.opened(home)
            stack.callback(os.close, handles[name])
            sync_seed(home / "objects")
            if (home / "cache").exists():
                sync_seed(home / "cache")
        pre = identity(homes["layer"])
        layer = homes["layer"] / "objects"
        seed = {q: (layer / q).stat().st_size for q in ("base/1", "layer.wal", "layer.init")}
        require(seed == {"base/1": len(image), "layer.wal": 40, "layer.init": 40}, "wrong initial log")
        initial_lengths = dict(seed)
        epoch = clock()
        for index, (order, offset, body) in enumerate(operations()):
            if index % 12 == 0:
                print("Edit", index, "of", SAMPLES * 2, flush=True)
            image[offset : offset + len(body)] = body
            for slot, name in enumerate(order):
                fd = handles[name]
                objects = homes[name] / "objects"
                prior = snapshot(objects) if name != "layer" else None
                row = timed(fd, offset, body, epoch)
                require(os.pread(fd, len(body), offset) == body, "wrong immediate bytes")
                if name == "layer":
                    require(identity(homes[name]) == pre, "replaced layer fixture")
                    seed["layer.wal"] += len(body) + 144
                    require((layer / "layer.wal").stat().st_size == seed["layer.wal"], "wrong WAL growth")
                else:
                    now = snapshot(objects)
                    changed = sorted(k for k in now if now[k] != prior.get(k))
                    require(
                        prior.keys() <= now.keys() and len(changed) == 1 and changed[0] not in prior,
                        "unexpected LSVD mutation",
                    )
                    if name == "lsvd_durable":
                        groups.append(changed)
                rows[name].append(dict(slot=slot, offset=offset, width=len(body), **row))
            if (index + 1) % SAMPLES == 0:
                expected = lab.digest(image)
                for name, home in homes.items():
                    checks[name].append(lab.checkpoint(name.split("_")[0], home, expected))
    receipts = json.loads((homes["lsvd_durable"] / "receipt.json").read_bytes())
    for row, observed, receipt in zip(rows["lsvd_durable"], groups, receipts, strict=True):
        require(receipt.pop("names") == observed, "adapter applied wrong barrier")
        require(
            sum(receipt.values()) <= row["fsync_ns"] and min(receipt.values()) >= 0,
            "nested spans disagree",
        )
        row["durable"] = receipt
    return dict(
        checks=checks,
        rows=rows,
        verified_object_sets=len(groups),
        initial_lengths=initial_lengths,
        final_lengths=seed,
        system=lab.guest.system(),
        binaries={"layer": lab.digest(lab.BINARY.read_bytes()), "lsvd": lab.digest(lab.LIB.read_bytes())},
        clock=vars(time.get_clock_info("monotonic")),
        identities_unchanged=True,
    )


if __name__ == "__main__":
    os.umask(0o077)
    with tempfile.TemporaryDirectory(dir="/tmp") as folder:
        root = Path(folder)
        lab.seed(root)
        out = run(root)
    with Path("matched.json").open("x") as target:
        json.dump(out, target)
