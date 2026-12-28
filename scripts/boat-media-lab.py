"""Generate, publish and verify a large movie on a disposable Boat guest.

Run on the Mac from a clean, trusted revision. One billable guest, no
snapshots or inherited account secrets, no published ports. Only small test
reports and requested spans of the movie move from the guest to the Mac.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import http.client
import importlib.util
import json
import os
import platform
import re
import signal
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from media_lab.mac_probe import measure

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("lab", ROOT / "scripts/boat-lab.py")
boat = importlib.util.module_from_spec(spec)
spec.loader.exec_module(boat)


def require(condition, reason):
    if not condition:
        raise RuntimeError(reason)


def wait_ready(tunnel, port):
    for _ in range(100):
        require(tunnel.poll() is None, "private Boat tunnel closed")
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
        try:
            conn.request("GET", "/healthz")
            response = conn.getresponse()
            if response.status == 200 and json.loads(response.read(128)) == {"ok": True}:
                return
        except (OSError, http.client.HTTPException):
            pass
        finally:
            conn.close()
        time.sleep(0.25)
    raise TimeoutError("gateway did not answer")


def exercise(lab, vm, archive, temp, mib, inspect, recovery, drive=False):
    print("Installing pinned toolchain, checking archive and building Blood", flush=True)
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    lab.call("ssh", vm, f"umask 077; mkdir {lab.work}")
    lab.call("files", "put", vm, archive, f"{lab.work}/source.tar")
    lab.shell(
        vm,
        f"echo '{digest}  source.tar' | sha256sum -c -; "
        f'test "$(git get-tar-commit-id < source.tar)" = {lab.revision}; tar xf source.tar',
    )
    script = "bash scripts/media_lab/guest.sh "

    def run(stage, timeout=90):
        lab.shell(vm, script + stage, timeout=timeout, log=stage.split()[0] + ".log")

    def launch(stage):
        job = json.loads(
            lab.call(
                "exec",
                "--detach",
                vm,
                f"cd {lab.work} && exec timeout -k 10s 45m " + script + stage,
            )
        )
        require(int(job["pid"]) > 1, "unexpected Boat process ID")

    def fetch(name):
        report = lab.shell(vm, f"cat -- test-results/{name}")
        (lab.output / name).write_bytes(report)
        return report

    run("prepare", 750)
    binary = lab.shell(vm, "sha256sum drift").decode().split()[0]
    require(re.fullmatch("[0-9a-f]{64}", binary), "no Blood digest")
    launch("storage")
    run("create")
    launch("writer")
    print(f"Generating {mib} MiB of coded H.264 and publishing via the scoped agent", flush=True)
    run(f"render {mib}", 950)
    source = json.loads(fetch("source.json"))
    pin = fetch("pin").decode().strip()
    require(re.fullmatch("[0-9a-f]{64}", pin), "unexpected commit ID")
    uploaded = json.loads(fetch("upload.json"))
    preview_pin = fetch("preview-pin").decode().strip()
    tree = json.loads(fetch("tree.json"))
    require(
        re.fullmatch("[0-9a-f]{64}", preview_pin)
        and preview_pin != pin and tree["commit"] == preview_pin, "invalid preview commit",
    )
    files = {entry["path"]: entry for entry in tree["entries"] if entry["kind"] == "file"}
    original = files["Movies/Tide.mp4"]
    preview_size = files[f"Movies/.astra-previews/{original['content_id']}.mp4"]["size"]
    combined = json.loads(fetch("pair-upload.json"))
    location = fetch("location").decode().strip()
    middle = next(s["seconds"] for s in source["samples"] if s["name"] == "middle")
    require(
        location == f"astrafs://view/{preview_pin}?path=Movies%2FTide.mp4&at={middle}",
        "agent link is not pinned to the viewing copy",
    )
    require(
        original["size"] == source["file_bytes"]
        and 0 < preview_size < source["file_bytes"]
        and combined["upload_bytes"] == source["file_bytes"] + preview_size
        and combined["file_bytes"] == 0, "unexpected preview upload or original sent twice",
    )
    require(
        source["video_bytes"] >= mib << 20
        and uploaded["upload_bytes"] == source["file_bytes"]
        and uploaded["file_bytes"] == 0,
        "unexpected upload traffic",
    )
    print("Verifying history and byte-for-byte cold restore on the guest", flush=True)
    run("stop-writer")
    run("verify", 850)
    require(
        fetch("recovered.sha256").decode().split()[0] == source["sha256"], "restore hash mismatch"
    )
    restored = None
    if recovery:
        print("Backing up both branches and checking an offline restore", flush=True)
        run("recover", 850)
        backup = json.loads(fetch("backup.json"))
        restored = json.loads(fetch("restore.json"))
        require(
            restored["branches"] == 2
            and restored["native_audit"] and backup["native_audit"]
            and restored["manifest_sha256"] == backup["manifest_sha256"]
            and restored["object_bytes"] == backup["object_bytes"]
            and fetch("offline.sha256").decode().split()[0] == source["sha256"],
            "offline recovery mismatch",
        )
    launch("reader")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    with contextlib.ExitStack() as stack:
        log = stack.enter_context((lab.output / "tunnel.log").open("wb"))
        tunnel = subprocess.Popen(
            [
                *boat.BOAT,
                "forward",
                vm,
                "--remote",
                "18787",
                "--local",
                str(port),
                "--bind",
                "127.0.0.1",
            ],
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        stack.callback(boat.stop_process, tunnel)
        wait_ready(tunnel, port)
        token = temp / "viewer.token"
        with token.open("xb") as f:
            f.write(lab.shell(vm, f"cat /dev/shm/{lab.run}/tokens/viewer.token"))
        origin = f"http://127.0.0.1:{port}"
        print("Seeking into the cold cloud file from macOS", flush=True)
        measured = measure(
            origin,
            token,
            pin,
            "Movies/Tide.mp4",
            lab.output / "source.json",
            temp / "tools",
            lab.output,
            preview_pin=preview_pin,
            preview_size=preview_size,
        )
        if inspect:
            marker = lab.output / "finish"
            print(f"Manual inspection on branch media via {origin}, choose {token}", flush=True)
            print("Agent link for manual review", location, flush=True)
            print(f"Close the session early by creating {marker}", flush=True)
            until = min(time.monotonic() + inspect, lab.deadline - 120)
            while time.monotonic() < until and not marker.exists():
                time.sleep(0.5)
        run("stop-reader")
        ranges = [
            json.loads(line)
            for line in fetch("reader.log").decode().splitlines()
            if line.startswith("{")
        ]
        reads = [r for r in ranges if r.get("event") == "read"]
        require(
            reads and max(r["offset"] + r["length"] for r in reads) > mib << 20,
            "no confirmed reads beyond the target",
        )
        require(max(r["length"] for r in reads) <= 1 << 20, "oversized read")
        proxy_bytes = sum(r["length"] for r in reads if r["size"] == preview_size)
        require(proxy_bytes >= measured["preview"]["gatewayBytes"], "preview read evidence missing")
        if not inspect:
            require(proxy_bytes == measured["preview"]["gatewayBytes"], "unexpected preview traffic")
        total = sum(r["length"] for r in reads)
        require(total >= sum(r["gatewayBytes"] for r in measured.values()), "missing read trace")
        if not inspect:
            require(
                total == sum(r["gatewayBytes"] for r in measured.values()), "extra file traffic"
            )
        if mib >= 2048:
            require(total < source["file_bytes"] // 4, "macOS received too much data")
        live = None
        if drive:
            from media_lab.drive_probe import check_drive

            print("Mounting a writable Mac drive on a disposable fork", flush=True)
            launch("live")
            wait_ready(tunnel, port)
            run("fork-drive")
            credential = lab.shell(vm, f"cat /dev/shm/{lab.run}/tokens/desktop.token").decode().strip()
            live = check_drive(origin, credential, source, preview_pin, temp.resolve(), run)
            run("stop-live")
            trace = [json.loads(line) for line in fetch("live.log").decode().splitlines()
                     if line.startswith("{")]
            drive_reads = [entry for entry in trace if entry.get("event") == "read"]
            require(
                sum(r["length"] for r in drive_reads) == live["meter"]["file_bytes"]
                and max(r["offset"] + r["length"] for r in drive_reads) > mib << 20
                and max(r["length"] for r in drive_reads) <= 1 << 20,
                "inconsistent drive range accounting",
            )
            print("Checking native history and the restored original after Mac writes", flush=True)
            run("verify-drive", 850)
            require(
                fetch("roundtrip.sha256").decode().split()[0] == source["sha256"]
                and fetch("roundtrip-pin").decode().strip() == live["history_tip"],
                "drive round-trip on the guest disagrees with the original",
            )
            live["native_history_and_sha256"] = True
    return {
        "revision": lab.revision,
        "binary_sha256": binary,
        "archive_sha256": digest,
        "commit": pin,
        "preview_commit": preview_pin,
        "preview_bytes": preview_size,
        "upload_with_preview": combined,
        "offline_restore": restored,
        "drive": live,
        "verified_source_sha256": source["sha256"],
        "source_bytes": source["file_bytes"],
        "coded_video_bytes": source["video_bytes"],
        "upload": uploaded,
        "measured": measured,
        "including_inspection": {
            "file_bytes": total,
            "requests": len(reads),
            "max_offset": max(r["offset"] for r in reads),
            "largest_response": max(r["length"] for r in reads),
            "native_get_bytes": sum(r.get("get_bytes", 0) for r in ranges),
        },
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--new", type=int, required=True, choices=[1], help="start one billable guest"
    )
    parser.add_argument("--revision", required=True)
    parser.add_argument("--recovery", action="store_true", help="also exercise a full offline restore")
    parser.add_argument("--drive", action="store_true", help="test Mac file seeks and two-way guest sync")
    parser.add_argument("--mib", default=2048, type=int, choices=[64, 2048])
    parser.add_argument(
        "--inspect", default=0, type=int, help="optional manual Mac app interval, seconds"
    )
    args = parser.parse_args()
    require(sys.platform == "darwin", "a Mac is required for this proof")
    require(0 <= args.inspect <= 600, "inspect must be 0..600 seconds")
    os.chdir(ROOT)
    os.umask(0o077)
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    require(args.revision == sha, "run with the full trusted HEAD ID")
    subprocess.run(
        [
            "git",
            "diff",
            "--quiet",
            sha,
            "--",
            "scripts",
            "mac",
            "bridges",
            "store",
            "reference",
            "*.blood",
        ],
        check=True,
    )
    lab = boat.Lab(sha)
    print("Evidence directory", lab.output, flush=True)

    def interrupt(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupt)
    signal.signal(signal.SIGHUP, interrupt)
    with tempfile.TemporaryDirectory(prefix="astra-video-") as folder:
        temp = Path(folder)
        archive = temp / "source.tar"
        subprocess.run(["git", "archive", "--format=tar", "-o", archive, sha], check=True)
        subprocess.run(["bash", "mac/Tests/build-proofs.sh", temp / "tools"], check=True)
        if args.drive:
            from media_lab.drive_probe import build_provider

            build_provider(temp / "tools/provider")
            subprocess.run(["xcrun", "swiftc", "-parse-as-library", "-warnings-as-errors",
                            "-target", f"{platform.machine()}-apple-macosx14.0",
                            "mac/Drive/Seek.swift", "-o", temp / "tools/file-seek"], check=True)
        try:
            (vm,) = lab.launch(1)
            summary = exercise(lab, vm, archive, temp, args.mib, args.inspect, args.recovery, args.drive)
        except BaseException:
            if lab.owned:
                with contextlib.suppress(Exception):
                    lab.shell(
                        lab.owned[0],
                        "tail -n 30 test-results/{reader,writer}.log 2>/dev/null || true",
                        log="diagnostics.log",
                    )
            raise
        finally:
            signal.signal(signal.SIGINT, signal.SIG_IGN)
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            signal.signal(signal.SIGHUP, signal.SIG_IGN)
            lab.stop_owned()
            print("Stopped the disposable guest", flush=True)
        summary["stopped"] = True
        (lab.output / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
        print("Media proof passed", lab.output / "summary.json", flush=True)


if __name__ == "__main__":
    main()
