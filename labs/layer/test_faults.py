"""Optional Linux check. Pass the layer binary as argv[1] with strace on PATH."""

import errno
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

request = struct.Struct("<4sIQQ").pack
reply = struct.Struct("<IQ").pack
data = b"x" * 4096
read = request(b"READ", 1, 3, len(data))
stop = request(b"STOP", 0, 0, 0)
ok = reply(0, 0)


def check(binary, root, fault, count):
    (root / "base").mkdir()
    (root / "base/1").write_bytes(bytes(8192))
    trace = root / "trace"
    args = ["strace", "-qq", "-yy", "-s", "8", "-o", trace,
            "-e", "trace=fsync,fdatasync,pwrite64,pread64"]
    if fault:
        args += ["-e", f"inject={fault}"]
    frames = request(b"WRIT", 1, 3, len(data)) + data + read + request(b"SYNC", 0, 0, 0) + stop
    result = subprocess.run([*args, binary, root], input=frames, capture_output=True, timeout=15)
    lines = trace.read_text().splitlines()
    calls = [s for s in lines if s.startswith(("fsync(", "fdatasync(", "pwrite64("))]
    expected = ["fsync", "fsync", "fsync", "pwrite64", "pwrite64", "fsync"][:count]
    if [s.split("(")[0] for s in calls] != expected or any(
        s.startswith("pread64(") and "/base/1>" in s for s in lines
    ):
        raise AssertionError(lines)
    for i, line in enumerate(calls):
        target = root if i == 2 else root / "layer.wal"
        expected_fd = f"<{root}/.layer.init.blood-tmp-" if i == 1 else f"<{target}>"
        if expected_fd not in line or (i in (3, 4) and f", {40 if i == 3 else 8})" not in line):
            raise AssertionError(line)
    if fault and ("INJECTED" not in calls[-1] or "EIO" not in calls[-1]):
        raise AssertionError(calls)
    # SYNC failure is terminal. No successful barrier or STOP reply may follow.
    expected = ok + reply(0, len(data)) + data + (reply(errno.EIO, 0) if fault else ok + ok)
    if result.returncode != int(bool(fault)) or result.stdout != expected:
        raise AssertionError((fault, result.returncode, result.stderr, calls))

    # A skipped fsync leaves the complete new batch in cache. A missed tip
    # write leaves an inconsistent log, which must not expose either version.
    seen = subprocess.run([binary, root, "--read-only"], input=read + stop,
                          capture_output=True, timeout=10)
    payload = bytes(len(data)) if count == 4 else data
    expected = b"" if count == 5 else reply(0, len(data)) + payload + ok
    if seen.returncode != int(count == 5) or seen.stdout != expected:
        raise AssertionError((fault, seen.returncode, seen.stderr))
    if not fault:
        marker, wal = root / "layer.init", root / "layer.wal"
        stable = wal.read_bytes()
        marker.unlink()  # Simulate a valid pre-marker root.
        for injection in ("error=EIO", "signal=SIGKILL"):
            run = subprocess.run([*args, "-e", f"inject=fsync:{injection}:when=2", binary, root],
                                 input=read + stop, capture_output=True, timeout=10)
            if not run.returncode or run.stdout or marker.exists() or wal.read_bytes() != stable:
                raise AssertionError(("interrupted marker publication", run.stderr))
        retry = subprocess.run([binary, root], input=read + stop, capture_output=True, timeout=10)
        if retry.returncode or retry.stdout != expected or not marker.exists() or wal.read_bytes() != stable:
            raise AssertionError(("could not resume marker publication", retry.stderr))
    print(f"{fault or 'clean'} passed with {count - 3} publication calls, no base pread, replay checked")


if __name__ == "__main__":
    for fault, count in [("", 6), ("pwrite64:error=EIO:when=1", 4),
                         ("pwrite64:error=EIO:when=2", 5), ("fsync:error=EIO:when=4", 6)]:
        with tempfile.TemporaryDirectory(prefix="layer-fault-") as name:
            check(Path(sys.argv[1]).resolve(strict=True), Path(name).resolve(), fault, count)
