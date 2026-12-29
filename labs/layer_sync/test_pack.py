"""Black-box APACK01 byte oracle. Pass the exporter, optionally astra-layer."""

import argparse
import fcntl
import hashlib
import json
import os
import random
import resource
import statistics
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ZERO = bytes(32)
LOG = b"ALOG/01\n"
ANCHORED = b"ALOG/02\n"
MIB = 1 << 20


def sha(data):
    return hashlib.sha256(data).digest()


def seed(root, files):
    (root / "base").mkdir(parents=True)
    for fid, data in files.items():
        (root / "base" / str(fid)).write_bytes(data)
    return root / "layer.wal"


def fingerprint(files):
    h = hashlib.sha256(b"ABASE01\n")
    for fid, data in sorted(files.items()):
        h.update(struct.pack("<IQ", fid, len(data)) + sha(data))
    return h.digest()


def portable(base, writes, parent=ZERO, seq=1):
    return (b"APACK01\n" + base + parent + struct.pack("<QQ", seq, len(writes))
            + b"".join(struct.pack("<IIQ", i, len(data), offset) + data
                       for i, offset, data in writes))


def batch(root, at, writes, prior=ZERO):
    stamps = {}
    for fid, _, _ in writes:
        if fid not in stamps:
            st = (root / "base" / str(fid)).stat()
            stamps[fid] = st.st_size, st.st_dev, st.st_ino, st.st_ctime_ns
    body = b"".join(struct.pack("<IIQQQQQ", i, len(data), pos, *stamps[i]) + data
                    for i, pos, data in writes)
    raw = b"BATCH/1\n" + struct.pack("<QQQ", at, 96 + len(body), len(writes)) + prior + body
    return raw + sha(raw)


def command(root, start, end, parent=ZERO, seq=1):
    return [args.pack, root, str(start), str(end),
            parent.hex() if isinstance(parent, bytes) else parent, str(seq)]


def cached(cache, cmd):
    return [cmd[0], "--cache", cache, *cmd[1:]]


def run(cmd, reject=False):
    p = subprocess.run(cmd, env={}, timeout=60, capture_output=True)
    if reject:
        assert p.returncode == 1 and not p.stdout, (cmd, p.returncode, len(p.stdout))
    else:
        assert p.returncode == 0, (cmd, p.stderr)
    return p.stdout


def check(root):
    files = {10: b"abcde", 1: b"b"*100, 9: b""}
    wal = seed(root, files)
    base = fingerprint(files)
    assert run([args.pack, "fingerprint", root]) == base.hex().encode() + b"\n"
    alias = root.parent / "root-link"
    alias.symlink_to(root, target_is_directory=True)
    run([args.pack, "fingerprint", str(alias)+"/."], True)
    ancestor = root.parent / "parent-link"
    ancestor.symlink_to(root.parent, target_is_directory=True)
    assert run([args.pack, "fingerprint", ancestor/root.name]) == base.hex().encode()+b"\n"
    a = [(10, 1, b"XYZ"), (1, 0, b"hi")]
    b = [(10, 2, b"x\x00"), (1, 99, b"\xff"), (10, 2, b"z")]
    first = batch(root, 8, a)
    cut = 8 + len(first)
    second = batch(root, cut, b, first[-32:])
    raw = LOG + first + second
    end = len(raw)
    wal.write_bytes(raw)
    prefix = portable(base, a)
    parent = sha(prefix)
    assert parent.hex() == "bc8d6b53ea4bd8e644f3b085ac2f7cef607d6e30a214937f8f55da5f19bf95c4"
    assert run(command(root, 8, cut)) == prefix
    assert run(command(root, cut, end, parent, 2)) == portable(base, b, parent, 2)
    assert run(command(root, 8, end)) == portable(base, a+b) == run(command(root, 8, end))
    assert wal.read_bytes() == raw
    for lo, hi in [(0,end), (7,cut), (8,8), (9,end), (8,cut-1), (8,cut+1),
                   (cut+1,end), (end,cut), (cut,end+1), (-1,cut), (8,1 << 64)]:
        run(command(root, lo, hi), True)
    for digest, seq in [(ZERO, 0), (ZERO, 2), (parent, 1), ("aa", 2),
                        ("A"*64, 2), ("g"*64, 2), (parent, 1 << 64)]:
        run(command(root, 8, end, digest, seq), True)

    # A valid selection cannot hide damaged history before or after it.
    for broken in (b"", LOG, raw[:cut-1], raw[:-1], raw+b"x",
                   b"?" + raw[1:], raw[:-1] + bytes([raw[-1]^1]),
                   LOG + first + batch(root, cut, b)):
        wal.write_bytes(broken)
        run(command(root, 8, cut), True)
    damaged = bytearray(raw)
    damaged[8+64+48] ^= 1
    wal.write_bytes(damaged)
    run(command(root, cut, end, parent, 2), True)

    # Re-seal mutations to challenge the parser independently of the hash.
    for pos, value, fmt in [(0,0,"Q"), (8,7,"Q"), (16,2**64-1,"Q"),
                            (24,0,"Q"), (24,1,"Q"), (24,65537,"Q"), (32,1,"Q"),
                            (64,0,"I"), (64,77,"I"), (68,0,"I"), (68,99,"I"),
                            (72,3,"Q"), (72,2**64-1,"Q"), (80,7,"Q"),
                            (88,2**64-1,"Q"), (96,0,"Q"), (104,0,"Q")]:
        body = bytearray(first[:-32])
        struct.pack_into("<"+fmt, body, pos, value)
        wal.write_bytes(LOG + body + sha(body))
        run(command(root, 8, cut), True)

    wal.write_bytes(raw)
    old = root / "base" / "10"
    old.rename(root / "previous")
    old.write_bytes(files[10])
    run(command(root, cut, end, parent, 2), True)
    assert run([args.pack, "fingerprint", root]) == base.hex().encode() + b"\n"
    old.unlink()
    old.symlink_to(root / "previous")
    run([args.pack, "fingerprint", root], True)
    old.unlink()
    for name in ("0", "01", "1000001", "non-numeric"):
        path = root / "base" / name
        path.write_bytes(b"")
        run([args.pack, "fingerprint", root], True)
        path.unlink()


def anchored(root):
    files = {1: b"abcde"}
    wal = seed(root, files)
    a, b = [(1, 2, b"A")], [(1, 0, b"BC")]
    first = batch(root, 40, a)
    cut = 40 + len(first)
    second = batch(root, cut, b, first[-32:])
    raw = ANCHORED + second[-32:] + first + second
    wal.write_bytes(raw)
    prefix = portable(fingerprint(files), a)
    assert run(command(root, 40, cut)) == prefix
    assert run(command(root, cut, len(raw), sha(prefix), 2)) == portable(
        fingerprint(files), b, sha(prefix), 2)
    run(command(root, 8, cut), True)
    # Even an intact prefix fails when the expected tip no longer matches.
    for damaged in (raw[:39], raw[:cut], ANCHORED + ZERO + raw[40:],
                    ANCHORED + first[-32:] + raw[40:]):
        wal.write_bytes(damaged)
        run(command(root, 40, cut), True)


def reuse(root):
    files = {1: b"original", 12: b"abcdef"}
    wal = seed(root, files)
    cache = root.parent / "private"
    cache.mkdir(mode=0o700)
    record = cache / "apack-base-v1"
    base = root / "base"
    fp = [args.pack, "fingerprint", root]

    def fill():
        # Leave the source filesystem clock tick before expecting a durable hit.
        time.sleep(.02)
        expected = fingerprint(files)
        assert run(cached(cache, fp)) == expected.hex().encode()+b"\n"
        data = record.read_bytes()
        assert len(data) == 104 and data[:8] == b"AFCAC01\n"
        assert data[40:72] == expected and data[72:] == sha(data[:72])
        assert record.stat().st_mode & 0o777 == 0o600
        return data

    original = fill()  # No WAL needed.
    gen = record.stat()
    edits = [(1, 2, b"xyz")]
    batch1 = batch(root, 40, edits)
    raw = ANCHORED + batch1[-32:] + batch1
    wal.write_bytes(raw)
    export = cached(cache, command(root, 40, len(raw)))
    assert run(export) == portable(fingerprint(files), edits)
    assert (record.stat().st_ino, record.stat().st_ctime_ns) == (gen.st_ino, gen.st_ctime_ns)
    wal.write_bytes(ANCHORED + ZERO + batch1)
    run(export, True)
    wal.write_bytes(raw)
    for damaged in (original[:20], original[:40]+ZERO+original[72:]):
        record.write_bytes(damaged)
        assert fill() == original

    # An untouched file still participates, even with size and mtime restored.
    other = base / "12"
    st = other.stat()
    files[12] = b"ABCDEF"
    other.write_bytes(files[12])
    os.utime(other, ns=(st.st_atime_ns, st.st_mtime_ns))
    assert run(export) == portable(fingerprint(files), edits)
    changed = fill()
    assert changed != original
    other.rename(root / "previous")
    other.write_bytes(files[12])
    assert fill() != changed  # Same bytes, new inode.
    files[8] = b""
    (base / "8").touch()
    fill()
    (base / "8").unlink()
    del files[8]
    fill()
    (base / "01").touch()
    run(export, True)
    (base / "01").unlink()

    for unsafe in (root, base, root.parent / "cache-alias"):
        if not unsafe.exists():
            unsafe.symlink_to(cache, target_is_directory=True)
        run(cached(unsafe, fp), True)
    cache.chmod(0o755)
    run(export, True)
    cache.chmod(0o700)
    record.unlink()
    record.symlink_to(other)
    run(export, True)
    record.unlink()
    record.hardlink_to(other)
    run(export, True)
    record.unlink()
    assert other.read_bytes() == files[12]
    # Two empty inventories differ only by the directory generation.
    base.rename(root / "saved")
    base.mkdir()
    files.clear()
    first = fill()
    base.rename(root / "empty")
    base.mkdir()
    assert fill() != first


def mutation(root, subject):
    files = {1: b"hello", 2: b"world"}
    wal = seed(root, files)
    cache = root.parent / (subject + "-cache")
    cache.mkdir(mode=0o700)
    edits = [(1, 0, b"hi")]
    batch1 = batch(root, 40, edits)
    raw = ANCHORED + batch1[-32:] + batch1
    wal.write_bytes(raw)
    export = cached(cache, command(root, 40, len(raw)))
    time.sleep(.02)
    assert run(export) == portable(fingerprint(files), edits)
    # Hold the append lock while changing the inventory or its path.
    with wal.open("rb") as fp:
        fcntl.flock(fp, fcntl.LOCK_EX)
        with subprocess.Popen(export, env={}, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as p:
            try:
                time.sleep(.05)
                assert p.poll() is None
                if subject == "file":
                    other = root / "base" / "2"
                    st = other.stat()
                    files[2] = b"WORLD"
                    other.write_bytes(files[2])
                    os.utime(other, ns=(st.st_atime_ns, st.st_mtime_ns))
                else:
                    path = root if subject == "root" else root / subject
                    path.rename(root.parent / ("old-" + subject))
                    path.mkdir()
            finally:
                fcntl.flock(fp, fcntl.LOCK_UN)
            out, _ = p.communicate(timeout=10)
            if subject != "file":
                assert (p.returncode, out) == (1, b"")
                return
            # A child scheduled late can observe the new inventory at startup.
            assert (p.returncode, out) in [(1,b""), (0,portable(fingerprint(files), edits))]
    assert run(export) == portable(fingerprint(files), edits)


def bounds(root):
    files = {1: b"!" * (4*MIB+1)}
    wal = seed(root, files)
    base = fingerprint(files)
    for n, length, bad in [(1,4*MIB,False), (1,4*MIB+1,True),
                           (65536,1,False), (65537,1,True)]:
        writes = [(1,0,b"x"*length)] * n
        raw = LOG + batch(root, 8, writes)
        wal.write_bytes(raw)
        got = run(command(root, 8, len(raw)), bad)
        if not bad:
            assert got == portable(base, writes)
    with wal.open("wb") as fp:
        fp.truncate(128*MIB+1)
    run(command(root, 8, 128*MIB+1), True)


def locking(root):
    files = {1:b"original"}
    wal = seed(root, files)
    writes = [(1, 2, b"new")]
    raw = LOG + batch(root, 8, writes)
    with wal.open("wb", buffering=0) as fp:
        fcntl.flock(fp, fcntl.LOCK_EX)
        fp.write(raw[:-1])
        proc = subprocess.Popen(command(root, 8, len(raw)), env={}, stdout=subprocess.PIPE)
        try:
            time.sleep(.05)
            assert proc.poll() is None
            fp.write(raw[-1:])
            fcntl.flock(fp, fcntl.LOCK_UN)
            out, _ = proc.communicate(timeout=10)
            assert proc.returncode == 0 and out == portable(fingerprint(files), writes)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
    link = root / "alias"
    link.hardlink_to(wal)
    run(command(root, 8, len(raw)), True)
    wal.unlink()
    wal.symlink_to(link)
    run(command(root, 8, len(raw)), True)


def session(root):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
    from layer_client import Layer

    files = {13:b"b" * 16384, 2:b"a" * 8192, 1:b"untouched"}
    a, b = [(13,4096,b"abc"), (2,3,b"def")], [(13,4097,b"last")]
    exports = []
    for name in ("left", "right"):
        host = root / name
        wal = seed(host, files)
        with Layer(args.layer, host) as layer:
            for edit in a:
                layer.write(*edit)
            layer.sync()
            cut = wal.stat().st_size
            layer.write(*b[0])
            start = {LOG: 8, ANCHORED: 40}[wal.read_bytes()[:8]]
            prefix = run(command(host, start, cut))
            assert prefix == portable(fingerprint(files), a)
            layer.sync()
            suffix = run(command(host, cut, wal.stat().st_size, sha(prefix), 2))
            assert suffix == portable(fingerprint(files), b, sha(prefix), 2)
            assert layer.read(13,4096,5) == b"alast"
            exports.append((prefix, suffix, wal.read_bytes()))
            if name == "right":
                cache = root / "session-cache"
                cache.mkdir(mode=0o700)
                export = cached(cache, command(host, start, cut))
                assert run(export) == prefix
                files[1] = b"UNTOUCHED"
                (host / "base" / "1").write_bytes(files[1])
                assert run(export) == portable(fingerprint(files), a)
                (host / "base" / "2").write_bytes(b"B" * 8192)
                run(export, True)
    assert exports[0][:2] == exports[1][:2] and exports[0][2] != exports[1][2]


def benchmark(root, repeats):
    rng = random.Random(73)
    files = {1:rng.randbytes(64*MIB)}
    wal = seed(root, files)
    base = fingerprint(files)
    cache = root.parent / "bench-cache"
    cache.mkdir(mode=0o700)
    record = cache / "apack-base-v1"
    for n, width in [(0,0), (1,4096), (128,4096), (128,16384)]:
        writes = [(1, i*131072, rng.randbytes(width)) for i in rng.sample(range(512), n)]
        body = batch(root, 40, writes) if n else b""
        raw = ANCHORED + body[-32:] + body if n else b""
        wal.write_bytes(raw)
        expected = portable(base, writes) if n else base.hex().encode()+b"\n"
        cmd = command(root, 40, len(raw)) if n else [args.pack, "fingerprint", root]
        timings = {mode: ([], []) for mode in ("full", "fill", "hit")}
        for _ in range(repeats):
            record.unlink(missing_ok=True)
            for mode, (wall, cpu) in timings.items():
                argv = cmd if mode == "full" else cached(cache, cmd)
                before = resource.getrusage(resource.RUSAGE_CHILDREN)
                start = time.perf_counter_ns()
                out = run(argv)
                wall.append((time.perf_counter_ns()-start)/1e6)
                after = resource.getrusage(resource.RUSAGE_CHILDREN)
                cpu.append(1000*(after.ru_utime-before.ru_utime+after.ru_stime-before.ru_stime))
                assert out == expected
                if mode == "fill":
                    generation = record.stat().st_ino
                if mode == "hit":
                    assert generation == record.stat().st_ino
        for mode, (wall, cpu) in timings.items():
            print(json.dumps(dict(mode=mode, edits=n, width=width, wal=len(raw), output=len(expected),
                              wall_ms=round(statistics.median(wall),3),
                              child_cpu_ms=round(statistics.median(cpu),3),
                              samples=[round(v,3) for v in wall])))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pack", type=Path)
    parser.add_argument("layer", type=Path, nargs="?")
    parser.add_argument("--benchmark", type=int, default=0, metavar="REPEATS")
    args = parser.parse_args()
    if not __debug__ or args.benchmark < 0:
        parser.error("enable assertions and use nonnegative repeats")
    args.pack = args.pack.resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="apack-") as tmp:
        root = Path(tmp).resolve()
        check(root / "oracle")
        anchored(root / "anchored")
        reuse(root / "reuse")
        for subject in ("file", "root", "base", "layer.wal"):
            mutation(root / ("mutation-" + subject), subject)
        bounds(root / "bounds")
        locking(root / "lock")
        if args.layer:
            session(root / "hosts")
        if args.benchmark:
            benchmark(root / "bench", args.benchmark)
    print("APACK01 byte, identity, boundary, integrity, lock and cache checks passed")
