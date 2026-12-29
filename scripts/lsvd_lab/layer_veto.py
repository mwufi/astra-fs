"""Check loss of a complete WAL suffix and other local replay faults on synthetic files.

Use only with a trusted layer executable on the disposable Linux guest. Both
reader and writer must refuse damaged inputs before the revised build is timed.
The original format is included as a known-failing control.
"""

import argparse
import hashlib
import json
import os
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

REQUEST = struct.Struct("<4sIQQ")
REPLY = struct.Struct("<IQ")
CASES = ("clean", "missing_batch", "torn_tail", "changed_base")
MODES = ("reader", "writer")
OLD = "26d60c37a1ec412f96f1079c8121ec19f1f198f8"


def require(value, message):
    if not value:
        raise ValueError(message)


def invoke(binary, root, mode, prior, complete):
    command = [binary, root]
    if mode == "reader":
        command.append("--read-only")
    frames = REQUEST.pack(b"READ", 1, 0, len(complete)) + REQUEST.pack(b"STOP", 0, 0, 0)
    proc = subprocess.run(command, input=frames, capture_output=True, env={}, timeout=15)
    if proc.returncode == 1 and not proc.stdout:
        return "rejected"
    require(proc.returncode == 0, "unexpected replay process failure")
    for name, body in (("prior", prior), ("complete", complete)):
        if proc.stdout == REPLY.pack(0, len(body)) + body + REPLY.pack(0, 0):
            return name
    raise ValueError("accepted torn or unexpected payload")


def probe(binary):
    from layer_client import Layer

    original = bytes(8192)
    first, second = b"A" * 4096, b"B" * 4096
    prior, complete = first + original[4096:], first + second
    results = {"sha256": hashlib.sha256(binary.read_bytes()).hexdigest(), "cases": {}}
    for case in CASES:
        with tempfile.TemporaryDirectory(dir="/tmp") as temp:
            root = Path(temp)
            base = root / "base/1"
            base.parent.mkdir()
            base.write_bytes(original)
            wal = root / "layer.wal"
            with Layer(binary, root) as client:
                require(client.write(1, 0, first) == len(first), "short first write")
                client.sync()
                boundary = wal.stat().st_size
                require(client.write(1, 4096, second) == len(second), "short second write")
                client.sync()
                require(client.read(1, 0, len(complete)) == complete, "dirty bytes differ")
            length = wal.stat().st_size
            require(base.read_bytes() == original and length > boundary, "invalid starting fixture")
            # Keep the latest header. This tests exact-boundary truncation,
            # not restoration of an older complete file and its old header.
            if case in ("missing_batch", "torn_tail"):
                with wal.open("r+b", buffering=0) as stream:
                    stream.truncate(boundary if case == "missing_batch" else length - 1)
                    os.fsync(stream.fileno())
            if case == "changed_base":
                other = root / "other"
                other.write_bytes(original)
                other.replace(base)
            before = wal.read_bytes()
            results["format"] = before[:8].decode("ascii").strip()
            outcomes = {}
            for mode in MODES:
                outcomes[mode] = invoke(binary, root, mode, prior, complete)
                require(wal.read_bytes() == before, "replay mutated the fixture")
            results["cases"][case] = outcomes
    return results


def validate(results):
    require(set(results) == {"control", "current"}, "missing format control")
    for label in results:
        entry = results[label]
        old = label == "control"
        require(entry["format"] == ("ALOG/01" if old else "ALOG/02"), "unexpected WAL format")
        require(set(entry["cases"]) == set(CASES), "missing corruption check")
        for case in CASES:
            expected = "complete" if case == "clean" else "rejected"
            if old and case == "missing_batch":
                expected = "prior"
            require(entry["cases"][case] == dict.fromkeys(MODES, expected), f"{label} failed {case}")


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--control", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    source = args.source.resolve(strict=True)
    sys.path.insert(0, str(source / "scripts"))
    results = {
        "control": probe(args.control.resolve(strict=True)),
        "current": probe(source / "labs/layer/astra-layer"),
    }
    print(json.dumps(results, indent=2), flush=True)
    validate(results)
    args.output.write_text(json.dumps(results, indent=2) + "\n")
