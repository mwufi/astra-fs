#!/usr/bin/env python3
"""Measure peer visibility of a 4 KiB save during a closed render upload.

DRIFT_BIN=/absolute/path/to/drift python3 -IB tests/bench_small_edit_during_render.py
DRIFT_BIN=/absolute/path/to/drift python3 -IB tests/bench_small_edit_during_render.py --mib 2048

This is a disposable native loopback workload. Run the same script and options
from the baseline and candidate checkouts. The first accepted render block
triggers the small save. Per-block ACK delay keeps transfer overlap observable.
"""

import argparse
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import threading
import time
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_astra_sync as peer
from bridges.cloud.staging import BLOCK, Staging

astra, sync_module = peer.astra, peer.astra_sync
EDIT = b"p" * 4096


def trial(mib, delay_ms, timeout):
    lab = peer.SyncTest()
    with contextlib.ExitStack() as stack:
        stack.callback(lab.doCleanups)
        lab.setUp()
        lab.seed()
        stack.enter_context(patch.dict(os.environ, lab.env))
        args = sync_module.arguments([str(lab.a), *lab.options])
        mac = sys.platform == "darwin"
        stop = threading.Event()
        ready = threading.Event()
        start_transfer = threading.Event()

        def checkpoint():
            if stop.is_set():
                raise SystemExit("benchmark stopped")

        size = mib << 20
        render = lab.a / "a-render.mov"
        first_block = threading.Event()
        finished = threading.Event()
        failures = []
        block_count = 0
        stage_append = Staging.append
        clock = {}

        def delayed(stage, actor, key, offset, payload, digest):
            nonlocal block_count
            reply = stage_append(stage, actor, key, offset, payload, digest)
            if len(payload) >= BLOCK:
                block_count += 1
                if block_count == 1:
                    clock["first_block_ns"] = time.perf_counter_ns()
                    first_block.set()
                time.sleep(delay_ms / 1000)
            return reply

        def run():
            try:
                with sync_module.workspace(
                    args, lab.api.origin, local_wal=mac, guard_open_files=mac,
                ) as folder, contextlib.closing(astra.Gateway(
                    lab.api.origin, lab.env["ASTRA_TOKEN_FILE"]
                )) as api:
                    worker = sync_module.Sync(args, folder, checkpoint=checkpoint)
                    worker.once(api)
                    ready.set()
                    if not start_transfer.wait(timeout):
                        raise TimeoutError("render was not prepared")
                    deadline = time.monotonic() + timeout
                    while time.monotonic() < deadline:
                        worker.once(api)
                        entries = {item["path"] for item in api.tree("shots")["entries"]}
                        if {"work/a-render.mov", "work/project.json"} <= entries:
                            return
                        time.sleep(0.01)
                    raise TimeoutError("both files did not publish before the deadline")
            except BaseException as exc:
                failures.append(exc)
            finally:
                ready.set()
                finished.set()

        with patch.object(Staging, "append", delayed):
            thread = threading.Thread(target=run, daemon=True)
            thread.start()
            if not ready.wait(timeout) or failures:
                stop.set()
                raise failures[0] if failures else TimeoutError("sync worker did not start")
            with render.open("xb", buffering=0) as stream:
                stream.truncate(size)
                os.pwrite(stream.fileno(), b"tail", size - 4)
                os.fsync(stream.fileno())
            baseline = lab.meter()["upload_bytes"]
            clock["start_ns"] = time.perf_counter_ns()
            start_transfer.set()
            if not first_block.wait(timeout):
                stop.set()
                if failures:
                    raise failures[0]
                raise TimeoutError("render did not send its first block")
            staged = lab.a / ".project-save"
            with staged.open("xb") as stream:
                stream.write(EDIT)
                stream.flush()
                os.fsync(stream.fileno())
            clock["edit_ns"] = time.perf_counter_ns()
            staged.replace(lab.a / "project.json")
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                tree = lab.api.tree("shots")
                paths = {item["path"] for item in tree["entries"]}
                if "work/a-render.mov" in paths and "render_ns" not in clock:
                    clock["render_ns"] = time.perf_counter_ns()
                if "work/project.json" in paths and "peer_ns" not in clock:
                    clock["small_before_render"] = "work/a-render.mov" not in paths
                    output = io.BytesIO()
                    lab.api.read(tree["commit"], "work/project.json", output, len(EDIT))
                    if output.getvalue() != EDIT:
                        raise AssertionError("peer did not read the exact small edit")
                    clock["peer_ns"] = time.perf_counter_ns()
                if finished.is_set() and "peer_ns" in clock and "render_ns" in clock:
                    break
                time.sleep(0.025)
            else:
                stop.set()
                raise TimeoutError("peer visibility or render completion timed out")
            thread.join(2)
        if failures:
            raise failures[0]
        if thread.is_alive():
            raise AssertionError("sync worker did not finish")
        uploaded = lab.meter()["upload_bytes"] - baseline
        tree = lab.api.tree("shots")
        render_entry = next((item for item in tree["entries"] if item["path"] == "work/a-render.mov"), None)
        if render_entry is None or render_entry.get("size") != size:
            raise AssertionError("render size was not published")
        tail = io.BytesIO()
        lab.api.read(tree["commit"], "work/a-render.mov", tail, size, size - 4, 4)
        if tail.getvalue() != b"tail":
            raise AssertionError("peer did not read the exact render tail")
        return {
            "engine": "native", "render_bytes": size, "edit_bytes": len(EDIT),
            "block_ack_delay_ms": delay_ms, "render_blocks": block_count,
            "first_block_ms": round((clock["first_block_ns"] - clock["start_ns"]) / 1e6, 2),
            "small_peer_ms": round((clock["peer_ns"] - clock["edit_ns"]) / 1e6, 2),
            "render_peer_ms": round((clock["render_ns"] - clock["edit_ns"]) / 1e6, 2),
            "small_before_render": clock["small_before_render"],
            "uploaded_bytes": uploaded,
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mib", type=int, default=64)
    parser.add_argument("--block-delay-ms", type=int, default=25)
    parser.add_argument("--timeout", type=int, default=180)
    opts = parser.parse_args()
    if not os.getenv("DRIFT_BIN"):
        parser.error("set DRIFT_BIN to an absolute native Blood binary")
    if not 16 <= opts.mib <= 4096 or not 0 <= opts.block_delay_ms <= 1000 or opts.timeout < 5:
        parser.error("use 16–4096 MiB, 0–1000 ms block delay, and at least 5 s timeout")
    print(json.dumps(trial(opts.mib, opts.block_delay_ms, opts.timeout)), flush=True)


if __name__ == "__main__":
    main()
