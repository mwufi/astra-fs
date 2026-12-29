"""Linux only. python3 -IB trace_metadata.py /path/to/old /path/to/new

Counts worker syscalls, including failed probes. Missing counters are zero.
Stat combines pathname and descriptor checks. Init includes observer replay.
"""

import json
import random
import re
import struct
import subprocess
import sys
import tempfile
from bisect import bisect_left
from collections import Counter
from pathlib import Path

N, BLOCK = 128, 4096


def trace(binary, root, commands, *flags):
    requests, replies = bytearray(), bytearray()
    ends, phases = [], []
    for phase, op, at, data in commands:
        requests.extend(struct.pack("<4sIQQ", op, int(bool(data)), at, len(data)))
        if op == b"WRIT":
            requests.extend(data)
        result = data if op == b"READ" else b""
        replies.extend(struct.pack("<IQ", 0, len(result)) + result)
        ends.append(len(requests))
        phases.append(phase)
    log = root / "trace"
    cmd = ["strace", "-qq", "-yy", "-s", "16", "-e", "trace=%file,%desc",
           "-o", log, binary, root, *flags]
    out = subprocess.run(cmd, input=requests, stdout=subprocess.PIPE,
                         check=True, timeout=60, env={}).stdout
    if out != replies:
        raise ValueError("unexpected protocol response or read data")

    # The worker reads at most the current header or payload. Count actual
    # input bytes to handle split reads and both single and split replies.
    counts = {phase: Counter() for phase in ["init", *phases]}
    phase, consumed = "init", 0
    for line in log.read_text(errors="replace").splitlines():
        if match := re.match(r"readv?\(0<.*\)\s+= (\d+)$", line):
            consumed += int(match[1])
            phase = phases[bisect_left(ends, consumed)]
            continue
        name = line.partition("(")[0]
        if "stat" in name:
            kind = "stat"
        elif name.startswith(("open", "pread")):
            kind = "open" if name.startswith("open") else "pread"
        elif name in ("fsync", "fdatasync"):
            kind = "sync"
        else:
            continue
        if f"{root}/.layer.init.blood-tmp-" in line:
            counts[phase][f"layer.init:{kind}"] += 1
            continue
        if f'<{root / "base"}>, "1",' in line:
            counts[phase][f"base/1:{kind}"] += 1
            continue
        for path in ("base/1", "base", "layer.wal", "layer.init"):
            if f'{root / path}"' in line or f"{root / path}>" in line:
                counts[phase][f"{path}:{kind}"] += 1
                break
    if consumed != len(requests) or not counts["init"]["layer.wal:open"]:
        raise ValueError("incomplete trace or unsupported strace output")
    return counts


def trial(binary, group):
    with tempfile.TemporaryDirectory(prefix="layer-trace-") as tmp:
        root = Path(tmp).resolve()
        (root / "base").mkdir(mode=0o700)
        image = random.Random(128).randbytes(2 * N * BLOCK)
        (root / "base/1").write_bytes(image)
        writes, covered, untouched = [], [], []
        stop = ("stop", b"STOP", 0, b"")
        for i in range(N):
            at = 2 * i * BLOCK
            data = bytes([i + 1]) * BLOCK
            writes.append(("write", b"WRIT", at, data))
            if (i + 1) % group == 0:
                writes.append(("sync", b"SYNC", 0, b""))
            covered.append(("covered", b"READ", at, data))
            untouched.append(("untouched", b"READ", at + BLOCK, image[at+BLOCK:at+2*BLOCK]))
        writer = trace(binary, root, [*writes, stop])
        observer = trace(binary, root, [*covered, *untouched, stop], "--read-only")
        return dict(binary=binary, edits_per_sync=group, writer=writer, observer=observer)


if __name__ == "__main__":
    if not sys.platform.startswith("linux") or len(sys.argv) < 2:
        raise SystemExit("Linux with strace required: trace_metadata.py BINARY [BINARY ...]")
    print(json.dumps([trial(binary, group) for binary in sys.argv[1:] for group in (128, 1)], indent=2))
