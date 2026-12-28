"""Exercise a real macOS mount on a fresh disposable lab branch."""

from __future__ import annotations

import contextlib
import errno
import json
import os
import platform
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "mac/Drive"), str(ROOT / "scripts")]
import astra
from filesystem import FileSystem
from journal import PAGE
from nfs import Volume, _mountinfo

MOVIE = "Movies/Tide.mp4"


def require(condition, reason):
    if not condition:
        raise RuntimeError(reason)


def converge(check):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        try:
            if check():
                return
        except OSError as error:
            if error.errno not in (errno.ENOENT, errno.ESTALE):
                raise
        time.sleep(0.2)
    raise TimeoutError("macOS did not observe the agent's new file state")


@contextlib.contextmanager
def attached(origin, credential, journal):
    home = Path(tempfile.mkdtemp(prefix="astra-media-drive-", dir="/private/tmp")).resolve()
    point = home / "Astra FS"
    point.mkdir(mode=0o700)
    try:
        with (
            contextlib.closing(astra.Gateway.session(origin, credential)) as api,
            contextlib.closing(FileSystem(api, "handoff", journal)) as fs,
            contextlib.closing(Volume(fs, fs.writable)) as volume,
        ):
            require(fs.scope == "Movies" and fs.writable and fs.patch_max, "unexpected drive grant")
            volume.mount(point)
            yield point, fs
    finally:
        # Never recurse into the mount, including on failed ejection.
        require(_mountinfo(point) is None, "lab drive still mounted")
        point.rmdir()
        home.rmdir()


def meter_delta(before, after, key):
    return after.get(key, 0) - before.get(key, 0)


def build_provider(binary):
    provider = ROOT / "mac/Provider"
    files = (
        "AstraDomain", "AstraExtension", "AstraFetchHandler", "AstraFetchRecovery",
        "AstraProviderIndex", "AstraProviderWriter", "IndexBridge", "Tests/ExtensionChecks",
    )
    subprocess.run(
        [
            "xcrun", "swiftc", "-swift-version", "6", "-target", f"{platform.machine()}-apple-macosx14.0",
            "-warnings-as-errors", "-parse-as-library", "-application-extension", "-D", "ASTRA_TEST",
            ROOT / "mac/App/WorkspaceAPI.swift", *(provider / (name + ".swift") for name in files),
            "-o", binary,
        ],
        check=True, timeout=120,
    )


def check_provider(api, credential, source, temp):
    late = next(s for s in source["samples"] if s["name"] == "late")
    reference = source["provider_page"]
    before = api.json("meter")
    parent = api.head("handoff")
    with tempfile.TemporaryDirectory(dir=temp) as work:
        home = str(Path(work).resolve())
        result = subprocess.run(
            [
                temp / "tools/provider", "--media", api.origin, parent,
                str(late["keyframe_offset"]), str(source["file_bytes"]), reference["sha256"],
            ],
            env={"PATH": "/usr/bin:/bin", "HOME": home, "CFFIXED_USER_HOME": home,
                 "TMPDIR": home, "NO_PROXY": "127.0.0.1,localhost"},
            cwd=home, input=credential + "\n", stdout=subprocess.PIPE, text=True, check=True, timeout=150,
        )
    proof = json.loads(result.stdout)
    pin = proof.pop("commit")
    after = api.json("meter")
    require(proof == reference and 0 < proof["length"] <= 4096, "File Provider page disagrees with producer")
    require(
        meter_delta(before, after, "file_bytes") == proof["length"] + len(b"from boat\n")
        and meter_delta(before, after, "ranges") == 2
        and meter_delta(before, after, "upload_bytes") == len(b"from provider\n")
        and not meter_delta(before, after, "whole_files"),
        "File Provider transferred unexpected data",
    )
    require(pin != parent and api.head("handoff") == pin, "missing provider change")
    print("File Provider callback verified", proof["length"], "bytes at", proof["offset"], flush=True)
    return {"page": proof, "requested": 1, "provider_commit": pin, "mounted_domain": False}


def check_drive(origin, credential, source, pin, temp, run):
    late = next(s for s in source["samples"] if s["name"] == "late")
    size = source["file_bytes"]
    with attached(origin, credential, temp / "journal") as (point, fs):
        movie = point / MOVIE
        require(fs.pin == pin and movie.stat().st_size == size, "wrong live movie")
        require(not any(p.name.endswith(".astrafile") for p in movie.parent.iterdir()), "link stub")
        initial = fs.api.json("meter")
        require(initial["file_bytes"] == 0, "mounting or listing downloaded a file")
        # A separate macOS process sees only a regular path. It has no token.
        seek = subprocess.run(
            [temp / "tools/file-seek", movie, str(late["seconds"])],
            env={"PATH": "/usr/bin:/bin", "HOME": str(temp)},
            check=True, capture_output=True, timeout=200,
        )
        decoded = json.loads(seek.stdout)
        require(
            decoded.get("frame") == late["frame"] and decoded["size"] == size
            and abs(decoded["actualSeconds"] - late["seconds"]) < 0.04,
            "native file reader did not decode the expected frame",
        )
        after = fs.api.json("meter")
        require(
            after["whole_files"] == 0 and 0 < after["file_bytes"] < size // 4
            and after["file_bytes"] == fs.status()["received"],
            "unexpected native seek traffic",
        )
        print("Native file seek", after["file_bytes"], "of", size, "bytes", flush=True)
        try:
            (point / "forbidden").write_bytes(b"denied")
        except PermissionError:
            pass
        else:
            raise RuntimeError("write outside the scoped branch grant")

        # Only this temporary branch receives the test marker. The original
        # movie and preview remain immutable on the agent's media branch.
        marker = b"ASTRA-DRIVE!"
        pos = size - 64
        with movie.open("r+b", buffering=0) as file:
            prior = os.pread(file.fileno(), len(marker), pos)
            require(len(prior) == len(marker) and prior != marker, "unexpected movie bytes")

            def patch(data):
                require(os.pwrite(file.fileno(), data, pos) == len(data), "short drive write")
                os.fsync(file.fileno())
                require(fs.synchronize(force=True), "missing write publication")
                require(not fs.status()["pending"], "edit still pending")

            patch(marker)
            edited = fs.api.json("meter")
            sent = meter_delta(after, edited, "patch_bytes")
            pulled = meter_delta(after, edited, "file_bytes")
            require(
                meter_delta(after, edited, "patches") == 1
                and 0 < sent <= 2 * PAGE and sent == meter_delta(after, edited, "upload_bytes")
                and 0 <= pulled <= 4 * PAGE,
                "a tiny edit transferred excessive data",
            )
            run("check-patch")
            patch(prior)
        print("Guest verified a 12-byte Mac edit. Patch payload", sent, "bytes", flush=True)

        # The agent receives a Mac save as an ordinary file, edits and moves
        # it, and sees a subsequent deletion from the Mac. Large files stay out.
        notes = movie.parent / "Notes"
        notes.mkdir()
        scratch = notes / ".writing"
        scratch.write_bytes(b"from mac\n")
        scratch.replace(notes / "draft.txt")
        require(fs.synchronize(force=True), "Mac note was not published")
        run("sync-agent")
        fs.synchronize(force=True)
        final = notes / "review.txt"
        converge(lambda: final.read_bytes() == b"from boat\n" and not (notes / "draft.txt").exists())
        provider = check_provider(fs.api, credential, source, temp)
        fs.synchronize(force=True)
        reply = notes / "reply.txt"
        converge(lambda: reply.read_bytes() == b"from provider\n" and not final.exists())
        run("sync-reply")
        fs.synchronize(force=True)
        accepted = notes / "finished.txt"
        converge(lambda: accepted.read_bytes() == b"accepted\n" and not reply.exists())
        pin = fs.api.head("handoff")
        commits = fs.api.json(f"log?ref={pin}&limit=2")["commits"]
        require([row["id"] for row in commits] == [pin, provider["provider_commit"]],
                "agent rename and replacement were not one commit")
        provider["agent_commit"] = pin
        accepted.unlink()
        notes.rmdir()
        run("sync-deletion")
        status = fs.status()
        require(not status["pending"] and not status["conflicts"], "unexpected pending work")
        finished = fs.api.json("meter")
        require(finished["whole_files"] == 0, "unexpected whole-file retrieval")
        return {
            "file": MOVIE,
            "provider": provider,
            "native_frame": decoded,
            "seek_bytes": after["file_bytes"],
            "seek_requests": after["ranges"],
            "mount_bytes": initial["file_bytes"],
            "patched_bytes": len(marker),
            "patch_payload": sent,
            "patch_fetch": pulled,
            "origin_patch_read": meter_delta(after, edited, "patch_read_bytes"),
            "origin_patch_write": meter_delta(after, edited, "patch_write_bytes"),
            "history_tip": status["commit"],
            "agent_verified_edit": True,
            "both_directions_and_deletion": True,
            "meter": finished,
        }
