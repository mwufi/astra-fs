"""Measure when a 4 KiB edit becomes readable beside a 33 MiB render.

DRIFT_BIN=/path/to/drift python3 -IB tests/bench_sync_upload_order.py

Each trial uses a fresh disposable loopback store. Only the render's prefix
changes the real sync order. The clock starts at Sync.once, after both local
saves. Pass time includes one peer HEAD and verified project read on a save.
A sparse fixture still transfers all 33 MiB for a stable render. The loopback
server optionally waits 50 ms before acknowledging each render block. The
changing case edits the render after each first block, through all retries.
Use a local APFS temporary folder on macOS for the guarded WAL configuration.
"""

import contextlib
import io
import json
import os
from pathlib import Path
import statistics
import sys
import time
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_astra_sync import SyncTest, astra, astra_sync
from bridges.cloud.staging import BLOCK, Staging

SIZE = 33 << 20
OLD, EDIT = (b'{"v":1}'.ljust(4096), b'{"v":2}'.ljust(4096))


def project_read(peer, pin, expected):
    assert peer.head("shots") == pin
    out = io.BytesIO()
    peer.read(pin, "work/project.json", out, len(expected))
    assert out.getvalue() == expected


def trial(first, mode, delay_ms):
    lab = SyncTest()
    with contextlib.ExitStack() as stack:
        stack.callback(lab.doCleanups)
        lab.setUp()
        stack.enter_context(patch.dict(os.environ, lab.env))
        stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
        args = astra_sync.arguments([str(lab.a), *lab.options])
        args.max_file_bytes = 32 << 20  # Desktop incoming cap, not an upload filter.
        mac = sys.platform == "darwin"
        folder = stack.enter_context(astra_sync.workspace(
            args, lab.api.origin, local_wal=mac, guard_open_files=mac,
        ))
        api = astra.Gateway(lab.api.origin, lab.env["ASTRA_TOKEN_FILE"])
        stack.callback(api.close)
        api.operation_timeout = lab.api.operation_timeout = 1
        sync = astra_sync.Sync(args, folder)
        sync.once(api)
        project = lab.a / "project.json"
        project.write_bytes(OLD)
        base = sync.once(api)["commit"]
        project_read(lab.api, base, OLD)
        before = lab.meter()["upload_bytes"]

        render = lab.a / ("a-render.mov" if first == "render" else "z-render.mov")
        writer = stack.enter_context(render.open("xb", buffering=0))
        writer.seek(SIZE - 4)
        writer.write(b"tail")
        os.fsync(writer.fileno())
        if mode == "closed":
            writer.close()
        save = lab.a / ".save"
        save.write_bytes(EDIT)
        save.replace(project)

        append, request = Staging.append, api.json
        blocks, plans, commits = [], [], []
        times = {}

        def ms():
            return round((time.perf_counter_ns() - start) / 1e6, 2)

        def planned(pin, plan, remote, missing):
            if not plans:
                assert pin == base and plan.put == {render.name, project.name}
            plans.append(ms())

        def delayed(stage, actor, key, offset, payload, digest):
            ack = append(stage, actor, key, offset, payload, digest)
            if len(payload) > len(EDIT):
                blocks.append(len(payload))
                if mode == "changing":
                    assert offset == 0
                    os.pwrite(writer.fileno(), bytes([len(blocks)]), SIZE - 1)
                if delay_ms:
                    time.sleep(delay_ms / 1000)
            return ack

        def observed(target, *args, **kwargs):
            reply = request(target, *args, **kwargs)
            if target.endswith("/commit"):
                item = "project" if reply["offset"] == len(EDIT) else "render"
                commits.append(item)
                times[item + "_ack_ms"] = ms()
                if item == "project":
                    project_read(lab.api, reply["commit"], EDIT)
                    times["peer_ms"] = ms()
            return reply

        sync.before_apply = planned
        with patch.object(Staging, "append", delayed), patch.object(api, "json", observed):
            start = time.perf_counter_ns()
            try:
                result = sync.once(api)
            except astra.Conflict:
                if mode != "changing":
                    raise
                result = None
            times["pass_ms"] = ms()

        uploaded = lab.meter()["upload_bytes"] - before
        pin = lab.api.head("shots")
        if mode == "changing":
            assert result is None and blocks == [BLOCK] * 4 and len(plans) == 4
            assert commits == (["project"] if first == "project" else [])
            assert "work/" + render.name not in lab.paths()
        else:
            assert result["commit"] == pin and result["uploaded"] == 2 and len(plans) == 1
            assert commits == [first, "project" if first == "render" else "render"]
            assert blocks == [BLOCK] * 4 + [SIZE % BLOCK]
            tail = io.BytesIO()
            lab.api.read(pin, "work/" + render.name, tail, SIZE, SIZE - 4, 4)
            assert tail.getvalue() == b"tail"
        project_read(lab.api, pin, EDIT if "project" in commits else OLD)
        assert uploaded == sum(blocks) + (len(EDIT) if "project" in commits else 0)
        return dict(first=first, mode=mode, delay_ms=delay_ms, planned_ms=plans[0],
                    conflict=result is None, attempts=len(plans), commits=commits,
                    upload_bytes=uploaded, render_puts=len(blocks), **times)


def main():
    print(json.dumps({"engine": "native" if os.getenv("DRIFT_BIN") else "reference",
                      "render_bytes": SIZE, "edit_bytes": len(EDIT)}))
    for mode, delay in (("closed", 0), ("closed", 50), ("open", 50), ("changing", 50)):
        rows = []
        for i in range(3):
            for first in (("render", "project") if i % 2 == 0 else ("project", "render")):
                rows.append(trial(first, mode, delay))
                print(json.dumps(rows[-1]), flush=True)
        for first in ("render", "project"):
            group = [r for r in rows if r["first"] == first]
            medians = {key: statistics.median(r[key] for r in group)
                       for key in group[0] if key.endswith("_ms") and key != "delay_ms"}
            print(json.dumps(dict(mode=mode, first=first, delay_ms=delay, median=medians)), flush=True)


if __name__ == "__main__":
    main()
