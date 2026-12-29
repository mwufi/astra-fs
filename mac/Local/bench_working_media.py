"""Upload a synthetic original, sync the small edit and seek on the same Mac.

Run on macOS with DRIFT_BIN, boto3 and Moto. --mount uses an isolated test
volume. --large sends over 2 GiB to loopback and needs space for staging.
"""

import argparse
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))
from bench_working_folder import MIB, check, desktop, digest, mounted_path, ms, offline, save, synthetic
import boat_working


def run(binary, large, mount):
    boundary = (2 << 30) if large else (32 << 20)
    media = "original.bin"
    # Sparse zeros keep fixture generation and pack storage small. The CLI
    # still has to hash and send every byte and the gateway stages every byte.
    # A distinct marker on both sides of the boundary catches offset mistakes.
    marker = digest("cut", 3 * MIB + 257)
    edit = digest("initial", 4096)
    with tempfile.TemporaryDirectory(prefix="astra-local-pair-", dir="/private/tmp") as scratch:
        home = Path(scratch)
        check(shutil.disk_usage(home).free > 2 * boundary + (3 << 30), "insufficient scratch space")
        source = home / media
        with source.open("xb") as out:
            out.seek(boundary - MIB)
            out.write(marker)
        size = source.stat().st_size
        app = boat_working.bundle(home, benchmark=True)
        with synthetic(binary, home, {"edit.txt": edit}, 0) as (fs, trace):
            def push(file):
                args = SimpleNamespace(source=file, path=file.name, branch="main",
                                       base=fs.api.head("main"), message="Agent handoff")
                with contextlib.redirect_stderr(io.StringIO()):
                    return offline.astra.push(fs.api, args)

            start = fs.api.json("meter")
            t0 = time.monotonic_ns()
            pin = push(source)
            result = dict(upload_ms=ms(t0), original_bytes=size, mounted=mount)
            fs.refresh()
            check(fs.pin == pin, "agent update not visible")
            after = fs.api.json("meter")
            result["upload_bytes"] = after["upload_bytes"] - start["upload_bytes"]
            check(result["upload_bytes"] == size, "expected a complete upload")
            with desktop(fs, home, app) as ready:
                initial = ready()
                work = home / ".astra-fs" / "Offline" / initial["key"] / offline.NAME
                check(initial["commit"] == pin and (work / "edit.txt").read_bytes() == edit,
                      "missing local project")
                check(not (work / media).exists(), "unexpected local original")
                local = digest("Mac edit", len(edit))
                result["local_save_ms"] = save(work, local)
                published = ready(pin)["commit"]
                check(published == fs.api.head("main"), "local change did not publish")
                received = io.BytesIO()
                fs.api.read(published, "edit.txt", received, len(local))
                check(received.getvalue() == local, "wrong edit at peer")
                peer = home / "edit.txt"
                peer.write_bytes(digest("agent edit", len(edit)))
                updated = push(peer)
                check(ready(published)["commit"] == updated, "peer changes missed")
                check((work / peer.name).read_bytes() == peer.read_bytes(), "wrong local edit")
                fs.refresh()
                check(fs.pin == updated, "drive is on a different revision")
                before = fs.api.json("meter")
                result["handoff_file_bytes"] = before["file_bytes"] - after["file_bytes"]
                check(result["handoff_file_bytes"] == 3 * len(edit), "unexpected handoff read")
                first_get = len(trace.events)
                with contextlib.ExitStack() as stack:
                    if mount:
                        root = stack.enter_context(mounted_path(fs))
                        fd = os.open(root / media, os.O_RDONLY)
                        stack.callback(os.close, fd)
                        check(os.fstat(fd).st_size == size, "mount truncated media")

                        def read(pos, length):
                            return os.pread(fd, length, pos)
                    else:
                        def read(pos, length):
                            return fs.read(fs.paths[media], pos, length)

                    def seek():
                        # Cross the signed-32-bit boundary, then read a clip beyond it.
                        t = time.monotonic_ns()
                        for start in (boundary - 4096, boundary + MIB + 8192):
                            offset = start - (boundary - MIB)
                            check(read(start, 65536) == marker[offset:offset + 65536], "wrong segment")
                        return ms(t)

                    result["seek_ms"] = seek()
                    replay = len(trace.events)
                    result["replay_ms"] = seek()
                end = fs.api.json("meter")
                result["returned_bytes"] = 4 * 65536
                result["helper_file_bytes"] = end["file_bytes"] - before["file_bytes"]
                result["seek_pack_bytes"] = sum(event[2] for event in trace.events[first_get:])
                result["total_pack_gets"] = len(trace.events) - first_get
                result["additional_gets_on_replay"] = len(trace.events) - replay
                check(0 < result["helper_file_bytes"] <= 8 * MIB, "unexpected helper traffic")
                check(0 < result["seek_pack_bytes"] <= 8 * MIB, "unexpected pack traffic")
                check(not (work / media).exists(), "deferred original became local")
                check(fs.api.head("main") == updated, "read changed branch")
                result.update(both_directions=True, original_deferred=True)
                return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--large", action="store_true")
    parser.add_argument("--mount", action="store_true")
    args = parser.parse_args()
    if sys.platform != "darwin":
        parser.error("requires macOS")
    print(json.dumps(run(Path(os.environ["DRIFT_BIN"]).resolve(strict=True), args.large, args.mount),
                     indent=2))
