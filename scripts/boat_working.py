"""Exercise a real packaging, sync and relaunch cycle in a disposable Mac home."""

from __future__ import annotations

import contextlib
import json
import os
import platform
import plistlib
import subprocess
import tempfile
import uuid
from pathlib import Path

import astra

MAC = Path(__file__).resolve().parents[1] / "mac"
SUBTREE = "Shared/Working"
CLOUD = (32 << 20) + 1


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def bundle(home, *, benchmark=False):
    contents = home / "Test.app/Contents"
    subprocess.run(["bash", MAC / "Local/package.sh", contents / "Resources/Workspace"],
                   check=True, timeout=20)
    executable = contents / "MacOS/Working"
    executable.parent.mkdir()
    (contents / "Info.plist").write_bytes(plistlib.dumps({
        "CFBundleIdentifier": "dev.astrafs.synthetic.working." + uuid.uuid4().hex,
        "CFBundleExecutable": "Working", "LSBackgroundOnly": True,
    }))
    test = "BenchDesktop.swift" if benchmark else "WorkingFolderChecks.swift"
    sources = [MAC / "App" / f"{name}.swift" for name in
               ("Helpers", "Offline", "Workspace", "WorkspaceAPI", "R2Account", "FolderClient")]
    subprocess.run(["xcrun", "swiftc", "-swift-version", "5", "-warnings-as-errors",
                    "-parse-as-library", "-target", f"{platform.machine()}-apple-macosx14.0",
                    *sources, MAC / "Local" / test, "-o", executable],
                   check=True, timeout=120)
    return executable


def working_handoff(url, token, update, check):
    """Start on the Mac, let a second client change the same project, then relaunch."""
    require(url.startswith("http://127.0.0.1:"), "expected a lab tunnel")
    with (tempfile.TemporaryDirectory(prefix="astra-work-test-", dir="/private/tmp") as scratch,
          contextlib.closing(astra.Gateway.session(url, token)) as api):
        def deferred_id(ref):
            # A rename or replacement can leave the skipped count unchanged.
            entries = api.tree(ref)["entries"]
            asset = next((e for e in entries if e["path"] == f"{SUBTREE}/cloud.bin"), None)
            require(asset and asset["kind"] == "file" and asset["size"] == CLOUD,
                    "missing or resized deferred asset")
            return astra.commit(asset.get("content_id"))

        seeded = deferred_id("main")
        home = Path(scratch)
        app = bundle(home)
        env = dict(HOME=scratch, CFFIXED_USER_HOME=scratch, TMPDIR=scratch, LANG="en_US.UTF-8",
                   PATH=os.defpath)

        def run(phase):
            process = subprocess.run([app, phase, url], env=env, cwd=home, check=True, timeout=200,
                                     input=(token + "\n").encode(), stdout=subprocess.PIPE)
            row = json.loads(process.stdout)
            require(row["phase"] == phase and row["deferred"] == 1
                    and row["commit"] == api.head("main"), "unexpected working folder report")
            require(deferred_id(row["commit"]) == seeded, "deferred asset content changed")
            return row

        start = api.json("meter")
        first = run("first")
        update()
        resumed = run("reopen")
        check()
        end = api.json("meter")
        read = end["file_bytes"] - start["file_bytes"]
        require(0 < read < 1 << 20 and first["commit"] != resumed["commit"],
                "unexpected whole-object download or missing edit")
        require(api.head("main") == resumed["commit"], "branch advanced during final working folder check")
        return dict(first=first["commit"], final=resumed["commit"],
                    save_to_commit_ms=first["save_to_commit_ms"],
                    deferred_bytes=CLOUD, file_bytes=read, both_directions=True, relaunched=True)


def exercise(lab, guests, url, desktop, private):
    """Each Linux client has its own scoped token. Mac credentials travel on stdin only."""
    a, b = guests
    agent = f"export ASTRA_BRANCH=main ASTRA_URL={url} ASTRA_TOKEN_FILE={private}/agent-a.token"
    worker = f"export ASTRA_BRANCH=main ASTRA_URL={url} ASTRA_TOKEN_FILE={private}/worker.token"
    once = f"python3 -IB scripts/astra_sync.py local-edits --once --subtree {SUBTREE} --max-file-bytes {32 << 20}"
    lab.shell(a, f"""
        {agent}
        printf 'from agent A\\n' > local-note
        truncate -s {CLOUD} cloud-only
        python3 -IB scripts/astra.py push local-note {SUBTREE}/note.txt
        python3 -IB scripts/astra.py push cloud-only {SUBTREE}/cloud.bin
    """, timeout=120, log="working-seed.log")

    def update():
        lab.shell(b, f"""
            {worker}
            {once}
            test ! -e local-edits/cloud.bin
            printf 'edited on Mac\\n' | cmp - local-edits/note.txt
            printf 'from agent B\\n' > local-edits/note.txt
            {once}
        """, timeout=100, log="working-peer.log")

    def check():
        lab.shell(a, f"""
            {agent}
            {once}
            test ! -e local-edits/cloud.bin
            printf 'from agent B\\n' | cmp - local-edits/note.txt
            printf 'while disconnected\\n' | cmp - local-edits/offline.txt
        """, timeout=100, log="working-check.log")

    result = working_handoff(url, desktop, update, check)
    pin = astra.commit(result["final"])
    lab.shell(a, f"env -i ./drift --store live-objects verify {pin} --history",
              timeout=100, log="working-history.log")
    return result
