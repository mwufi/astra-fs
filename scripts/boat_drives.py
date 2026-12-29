"""Private, disposable three-machine test for the Boat controller."""

from __future__ import annotations

import concurrent.futures
import contextlib
import errno
import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "mac/Drive"), str(ROOT / "scripts")]
import astra
from drive import Sync
from filesystem import FileSystem
from journal import PAGE
from nfs import Volume, _mountinfo


def expect(ok, message):
    if not ok:
        raise RuntimeError(message)


PEER_STEPS = {
    "a": ("create_request", "mac_answer", "rename_request", "marker_and_delete"),
    "b": ("linux_request", "edit_scene", "done_and_answer", "remove_answer"),
}


def peer_report(role, output):
    """Only retain known step names and bounded measurements from drive_peer."""
    report = {"role": role, "success": False}
    code, _, raw = output.partition(b"\n")
    if not re.fullmatch(rb"[0-9]{1,3}", code) or int(code) > 255:
        return report
    report["exit_code"] = int(code)
    if len(raw) > 4096:
        return report
    try:
        row = json.loads(raw)
    except (ValueError, RecursionError):
        return report
    if not isinstance(row, dict) or row.get("role") != role:
        return report
    labels = PEER_STEPS[role]
    if row.get("failed_step") in ("start", *labels, "unmount"):
        report["failed_step"] = row["failed_step"]
    for name in ("retries", "offset", "pread_bytes", "pwrite_bytes"):
        value = row.get(name)
        if type(value) is int and 0 <= value <= 16 << 20:
            report[name] = value
    if type(row.get("mount_exit")) is int and -255 <= row["mount_exit"] <= 255:
        report["mount_exit"] = row["mount_exit"]

    def timing(value):
        return type(value) in (int, float) and 0 <= value <= 460

    if timing(row.get("elapsed_s")):
        report["elapsed_s"] = row["elapsed_s"]
    steps = row.get("steps")
    if isinstance(steps, dict):
        report["steps"] = {key: steps[key] for key in labels if timing(steps.get(key))}
    pin = row.get("opened_commit")
    if (code == b"0" and row.get("success") is True and "failed_step" not in row
            and report.get("mount_exit") == 0 and isinstance(pin, str) and re.fullmatch("[0-9a-f]{64}", pin)):
        report.update(success=True, opened_commit=pin)
    return report


def run_peer(lab, vm, role, private, url):
    actor = {"a": "agent-a", "b": "worker"}[role]
    # Lab.shell enables pipefail. Preserve the timeout/peer status even on a
    # failed run, without sending raw stderr or an unbounded report to the log.
    command = f"""
        rc=0
        data=$(ASTRA_TOKEN_FILE={private}/{actor}.token ASTRA_BRANCH=main ASTRA_URL={url} \\
            timeout -k 15s 7m .venv/bin/python3 -IB scripts/drive_peer.py {role} 2>/dev/null \\
            | head -c 4097) || rc=$?
        printf '%s\\n%s' "$rc" "$data"
    """
    try:
        output = lab.shell(vm, command, timeout=460)
    except (OSError, RuntimeError, subprocess.SubprocessError):
        report = {"role": role, "success": False, "failed_step": "transport"}
    else:
        report = peer_report(role, output)
    (lab.output / f"drive-peer-{role}.log").write_text(json.dumps(report, sort_keys=True) + "\n")
    expect(report["success"], f"peer {role} failed at {report.get('failed_step', 'unknown')} "
           f"(exit {report.get('exit_code', 'unavailable')}, retries {report.get('retries', 'unknown')})")
    return report


def wait_for(check, workers):
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        for task in workers:
            if task.done():
                task.result()
        try:
            if check():
                return
        except OSError as error:
            if error.errno not in (errno.ESTALE, errno.ENOENT, errno.EAGAIN):
                raise
        time.sleep(0.25)
    raise TimeoutError("timed out waiting for cross-machine visibility")


def check_desktop(output, status, origin, token):
    """Preserve the actual failing counters and bounded, path-free peer evidence."""
    report = {key: status[key] for key in (
        "commit", "pending", "conflicts", "retained", "writable", "publications", "received",
    )}
    settled = status["conflicts"] == status["pending"] == 0
    if not settled:
        # Keep diagnostics out of the live race and never mask the assertion
        # with a lost tunnel, a private path or a raw gateway error.
        report["history"] = []
        try:
            with contextlib.closing(astra.Gateway.session(origin, token)) as api:
                tip = astra.commit(status["commit"])
                for child in api.json(f"log?ref={tip}&limit=10")["commits"][:10]:
                    pin = astra.commit(child["id"])
                    rows = {row["path"]: row for row in api.tree(pin)["entries"]}
                    report["history"].append({
                        "commit": pin,
                        "request": "Shared/request.txt" in rows,
                        "done": "Shared/done.txt" in rows,
                        "answer_mode": rows.get("Shared/answer.txt", {}).get("mode"),
                        "conflict_copies": sum(" (conflict " in path for path in rows),
                    })
        except (astra.Error, OSError, ValueError, TypeError, KeyError):
            report["history_incomplete"] = True
    (output / "drive-mac.json").write_text(json.dumps(report, sort_keys=True) + "\n")
    expect(settled, f"unresolved peer edits (pending={status['pending']}, "
           f"conflicts={status['conflicts']}, publications={status['publications']})")


@contextlib.contextmanager
def mac_drive(origin, token):
    scratch = Path(tempfile.mkdtemp(prefix="astra-peers-", dir="/private/tmp")).resolve()
    point = scratch / "Astra FS"
    point.mkdir(mode=0o700)
    try:
        with (
            tempfile.TemporaryDirectory(prefix="astra-state-") as folder,
            contextlib.closing(astra.Gateway.session(origin, token)) as api,
        ):
            fs = FileSystem(api, "main", Path(folder).resolve() / "journal")
            sync = Sync(fs)
            try:
                expect(fs.writable and fs.scope == "Shared", "unexpected desktop grant")
                with contextlib.closing(Volume(fs, True, browse=False)) as volume:
                    volume.mount(point)
                    sync.thread.start()
                    yield fs, point / "Shared"
            finally:
                expect(sync.finish(), "Mac drive did not finish publication")
    finally:
        expect(_mountinfo(point) is None, "drive remains mounted")
        point.rmdir()
        scratch.rmdir()


def recover_sparse(origin, token, base):
    """Reopen the client with no page cache, then publish just the queued bytes."""
    size = 16 << 20
    changes = {index * PAGE + 11: b"Z" for index in range(40)}
    with tempfile.TemporaryDirectory(prefix="astra-reopen-") as scratch:
        folder = Path(scratch).resolve() / "journal"
        with (
            contextlib.closing(astra.Gateway.session(origin, token)) as api,
            contextlib.closing(FileSystem(api, "main", folder)) as writer,
        ):
            expect(writer.scope == "Shared" and writer.writable and writer.pin == base,
                   "unexpected recovery test workspace")
            file = writer.lookup(writer.lookup(1, "Shared"), "scene.bin")
            expect(writer.getattr(file)["size"] == size, "wrong recovery fixture")
            for offset, value in changes.items():
                writer.write(file, offset, value)
            writer.fsync(file)
            dirty = writer.status()
            expect(dirty["pending"] == 1 and dirty["publications"] == 0,
                   "expected an unpublished journal")
        with (
            contextlib.closing(astra.Gateway.session(origin, token)) as api,
            contextlib.closing(FileSystem(api, "main", folder)) as resumed,
        ):
            expect(resumed.pin == base and resumed.status()["pending"] == 1,
                   "drive lost its local save")
            before = api.json("meter")
            expect(resumed.synchronize(force=True), "cold publication failed")
            expect(not resumed.synchronize(force=True), "duplicate publication")
            after = api.json("meter")
            status = resumed.status()
            expect(status["commit"] != base and status["conflicts"] == status["pending"] == 0,
                   "recovered branch did not settle")
            delta = {k: after.get(k, 0) - before.get(k, 0) for k in (
                "patches", "patch_bytes", "upload_bytes", "file_bytes",
                "whole_files", "patch_read_bytes", "patch_write_bytes",
                "patch_pack_gets", "patch_pack_puts",
            )}
            expect(delta["patches"] == 1 and delta["upload_bytes"] == delta["patch_bytes"] == len(changes)
                   and delta["file_bytes"] == delta["whole_files"] == status["received"] == 0,
                   "unexpected traffic after opening a cold journal")
            expect(delta["patch_pack_gets"] == delta["patch_pack_puts"] == 1,
                   "expected one read and one write of the 16 MiB fixture pack")
    # Construct the oracle from the fixture recipe without reading back the asset.
    expected = hashlib.sha256()
    for start in range(0, size, PAGE):
        page = bytearray(b"B" * PAGE)
        if start + 11 in changes:
            page[11:12] = changes[start + 11]
        if start + PAGE == size:
            page[-128:-118] = b"From-Linux"
        expected.update(page)
    return {"commit": astra.commit(status["commit"]), "dirty_pages": len(changes),
            "initial_read_bytes": dirty["received"], "after_restart": delta,
            "expected_sha256": expected.hexdigest()}


def exercise(lab, guests, boat, stop_process):
    """Each guest runs one live mount. No credential goes to command arguments or logs."""
    a, b = guests
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    private = lab.envfile + "-drives"
    print("Connecting two Linux FUSE mounts and one Mac volume to the same branch", flush=True)
    with contextlib.ExitStack() as stack:
        for vm in guests:
            lab.shell(vm, f"mkdir -m 700 {private}")
            stack.callback(lab.cleanup, "ssh", vm,
                           f"rm -f {private}/*.token {private}/clients; "
                           f"rmdir {private}")
        # Budget 12 minutes for the drives and 16 for the working folder.
        # Stay inside the 30-minute grants and reserve the hard-stop grace.
        gateway_deadline = min(time.monotonic() + 28 * 60, lab.deadline - 10)
        lab.shell(a, f"""
            auth() {{ python3 -IB scripts/astra_auth.py "$@" --expires-in 1800 \\
                --auth-file {private}/clients --output-dir {private}; }}
            auth init
            for role in worker desktop agent-a; do auth add --name "$role" --branch main --subtree Shared; done
            python3 -IB scripts/astra_auth.py revoke --name agent --auth-file {private}/clients
        """, log="drives-grants.log")

        def token(role):
            data = lab.shell(a, f"cat {private}/{role}.token")
            expect(re.fullmatch(rb"astra_v1_[0-9a-f]{64}\n?", data), "invalid lab grant")
            return data

        lab.shell(b, f"set -C; cat > {private}/worker.token", data=token("worker"))
        lifetime = int(gateway_deadline - time.monotonic())
        expect(lifetime > 0, "no time left for the live gateway")
        job = json.loads(lab.call(
            "exec", "--detach", a, f"cd {lab.work} && umask 077 && exec timeout -k 10s {lifetime}s "
            f".venv/bin/python3 -IB scripts/astra_gateway.py --bin {lab.work}/drift "
            f"--store live-objects --state live-staging --auth-file {private}/clients "
            f"--port {port} --init --trace >test-results/drives.json 2>test-results/drives.log",
        ))
        pid = str(job["pid"])
        expect(re.fullmatch("[1-9][0-9]{0,8}", pid) and int(pid) > 1, "unexpected gateway process ID")
        stack.callback(lab.cleanup, "exec", "--kill", pid, a)
        for vm in guests:
            log = stack.enter_context((lab.output / f"drives-{'a' if vm == a else 'b'}.tunnel").open("wb"))
            tunnel = subprocess.Popen([
                *boat, "forward", vm, "--remote", str(port), "--local", str(port), "--bind",
                "127.0.0.1", *(["--reverse"] if vm == b else []),
            ], stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True)
            stack.callback(stop_process, tunnel)

        for vm in guests:
            lab.shell(vm, f"curl -fsS --retry 12 --retry-delay 1 --retry-connrefused "
                          f"--max-time 5 {url}/healthz >/dev/null")
        lab.shell(a, f"""
            export ASTRA_URL={url} ASTRA_BRANCH=main ASTRA_TOKEN_FILE={private}/agent-a.token
            python3 -c 'from pathlib import Path; Path("seed").write_bytes(b"B" * (16 << 20))'
            python3 -IB scripts/astra.py push seed Shared/scene.bin
        """, timeout=85, log="drives-seed.log")

        desktop = token("desktop").decode().strip()
        with mac_drive(url, desktop) as (fs, shared):
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                workers = [
                    pool.submit(run_peer, lab, a, "a", private, url),
                    pool.submit(run_peer, lab, b, "b", private, url),
                ]
                request = shared / "request.txt"
                scene = shared / "scene.bin"
                answer = shared / "answer.txt"
                done = shared / "done.txt"

                def linux_edit():
                    if request.read_bytes() != b"agent A\n":
                        return False
                    with scene.open("rb", buffering=0) as file:
                        return os.pread(file.fileno(), 10, (16 << 20) - 128) == b"From-Linux"

                wait_for(linux_edit, workers)
                print("Mac read the Linux request and the edited tail of the asset", flush=True)
                stage = shared / ".review"
                stage.write_bytes(b"accepted\n")
                stage.replace(answer)
                wait_for(lambda: done.read_bytes() == b"agent A\n" and not request.exists()
                         and not answer.exists() and fs.status()["pending"] == 0, workers)
                results = [task.result(timeout=70) for task in workers]
            status = fs.status()
            check_desktop(lab.output, status, url, desktop)
        with contextlib.closing(astra.Gateway.session(url, desktop)) as check:
            tree = check.tree("main")
            paths = {row["path"] for row in tree["entries"]}
            meter = check.json("meter")
            expect(paths == {"Shared", "Shared/scene.bin", "Shared/done.txt"}
                   and tree["commit"] == status["commit"], "incorrect final branch")
            expect(meter["whole_files"] == 0 and 0 < meter["file_bytes"] < 4 << 20
                   and meter["patches"] == 1 and 0 < meter["patch_bytes"] <= 128 << 10,
                   "unexpected reads or sparse edit traffic")
        lab.shell(a, f"env -i ./drift --store live-objects verify {tree['commit']} --history",
                  timeout=90, log="drives-verify.log")
        print("Verified three mounted clients. Reopening a pending 40-page save.", flush=True)
        restart = recover_sparse(url, desktop, tree["commit"])
        pin = restart["commit"]
        digest = lab.shell(a, f"env -i ./drift --store live-objects cat {pin} Shared/scene.bin "
                              "| sha256sum", timeout=90).split()[0].decode("ascii")
        expect(digest == restart["expected_sha256"], "unexpected asset bytes after restart")
        restart["verified_sha256"] = digest
        lab.shell(a, f"env -i ./drift --store live-objects verify {pin} --history",
                  timeout=90, log="drives-restart.log")
        print("Verified the complete asset and history after a 40-byte cold save", flush=True)
        from boat_working import exercise as exchange_folder

        working = exchange_folder(lab, guests, url, desktop, private)
        print("Verified a Mac working folder, offline edit and relaunch with both Linux agents", flush=True)
        return {"linux": results, "mac": status, "meter": meter, "working_folder": working,
                "history_verified": True, "asset_bytes": 16 << 20, "restart": restart}
