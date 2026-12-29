"""An optional, ordinary local folder for one subdirectory of a writable branch."""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import os
import select
import signal
import sqlite3
import stat
import sys
import threading
from pathlib import Path

# Use only the sibling modules in the signed app, including in isolated Python.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from scripts import astra
from scripts import astra_sync as sync

NAME = "Astra Offline"


class Paused(Exception):
    pass


def private(parent, name, existing=False):
    if not existing:
        with contextlib.suppress(FileExistsError):
            os.mkdir(name, 0o700, dir_fd=parent)
    with sync.directory(parent, [name]) as child:
        st = os.fstat(child)
        if (st.st_uid != os.geteuid() or stat.S_IMODE(st.st_mode) != 0o700
                or st.st_dev != os.fstat(parent).st_dev):
            raise PermissionError("Unsafe offline directory")


def location(home, key, *, existing=False):
    """Never adopt a pre-existing work tree, follow links or overwrite a user folder."""
    root = sync.physical(home)
    with sync.directory(None, root.parts[1:]) as fd:
        st = os.fstat(fd)
        if st.st_uid != os.geteuid() or st.st_mode & 0o022:
            raise PermissionError("Unsafe home")
    for name in (".astra-fs", "Offline", key):
        with sync.directory(None, root.parts[1:]) as fd:
            private(fd, name, existing)
        root = root / name
    with sync.directory(None, root.parts[1:]) as fd:
        private(fd, "state", existing)
        # The ledger deliberately refuses to recreate a missing work tree.
        if existing or sync.info(fd, NAME) is not None:
            private(fd, NAME, existing)
    return root


def quiet(result):
    return not any(result[key] for key in (
        "uploaded", "downloaded", "renamed", "deleted_local", "deleted_remote",
        "created_local_dirs", "created_remote_dirs", "conflicts", "deferred_conflicts",
    ))


def run(config, home, stop, parent, publish, interval=3, *, notify_fd=None):
    origin = config["origin"]
    token = config["token"]
    branch = astra.branch(config["branch"])
    subtree = sync.checked(config["subtree"]) if config["subtree"] else ""
    pin = astra.commit(config["commit"])
    limit = config["fileLimit"]
    if limit not in (0, 32 << 20, 256 << 20, 1 << 30):
        raise ValueError("Unknown download limit")
    with contextlib.closing(astra.Gateway.session(origin, token)) as session:
        identity = session.origin
        if config["personal"]:
            if not identity.startswith("http://127.0.0.1:"):
                raise PermissionError("Local session required")
            # The personal server's port can change each time the app opens.
            identity = "personal-v1"
    key = hashlib.sha256(json.dumps([identity, branch, subtree, token]).encode()).hexdigest()
    resume = "resumeKey" in config
    check_deletions = resume or config.get("reviewDeletes") is True
    if resume and key != config["resumeKey"]:
        raise PermissionError("Working folder identity changed")
    root = location(home, key, existing=resume)
    args = sync.arguments([str(root / NAME), "--branch", branch, "--subtree", subtree,
                           "--state-dir", str(root / "state")])
    args.max_file_bytes = limit or None
    state = {"key": key, "commit": pin, "skipped": 0, "conflicts": 0, "deferredConflicts": 0,
             "phase": "starting"}
    last = None

    def send(**changes):
        nonlocal last
        if "busyCount" not in changes:
            state.pop("busyCount", None)
        state.update(changes)
        if last != state:
            publish(dict(state))
            last = dict(state)

    def stopped():
        return stop.is_set() or os.getppid() != parent

    def checkpoint():
        if stopped():
            raise Paused("stopping")

    reviewed = False
    approved_here = {}
    pending = {}
    with sync.directory(None, (root / "state").parts[1:]) as storage:
        wal = sync._local_apfs(storage)
    with sync.workspace(args, identity, pipe_token=True, require_binding=resume, local_wal=wal,
                        guard_open_files=sys.platform == "darwin") as folder:
        def check_plan(commit, plan, remote, missing):
            nonlocal reviewed
            checkpoint()
            if missing:
                # A remote rename of the selected directory must never look
                # like a request to erase its local contents.
                raise Paused("moved")
            if not reviewed and commit != pin:
                raise Paused("changed")
            # A disconnected machine may have lost a folder or a peer may
            # have recreated the selected root. Ask before replaying removals.
            approved_here.clear()
            if check_deletions and (plan.deletes_here or plan.deletes_there):
                # Confirm the exact scope, pinned branch and list. Equal counts
                # on a different set of paths do not carry permission forward.
                here, there = plan.deletes_here, plan.deletes_there
                marks = [folder.review_stamp(p, plan.delete_rows[p]) for p in here]
                selection = [key, commit, limit, here, marks, there]
                review = hashlib.sha256(json.dumps(selection).encode()).hexdigest()
                approved_here.update(zip(here, marks))
                accepted = config.get("approvedDeletes") == review
                if pending:
                    # Even a successful upload by this worker changes the pin.
                    accepted = commit == pin and not there and pending == approved_here
                if not accepted:
                    def sample(paths):
                        # Keep the private status line small even for deeply
                        # nested paths. Preserve the filename in the sample.
                        return [p if len(p.encode()) <= 512 else "…/" + p.rsplit("/", 1)[-1]
                                for p in paths[:3]]
                    state.update(deletesHere=len(here), deletesThere=len(there), reviewKey=review,
                                 sampleHere=sample(here), sampleThere=sample(there), commit=commit)
                    raise Paused("review")
                for path, row in plan.delete_rows.items():
                    if row["sha"] == sync.DIR:
                        row["review_stamp"] = approved_here[path]
                    elif path not in approved_here and any(p in approved_here for p in sync.ancestors(path)):
                        # A one-to-one move can install its successor yet
                        # leave the busy source under a reviewed directory.
                        approved_here[path] = folder.review_stamp(path, row)
            reviewed = True
            required = sum(remote[p]["size"] for p in plan.pull)
            space = os.fstatvfs(folder.root)
            if required and required > space.f_bavail * space.f_frsize:
                raise Paused("space")
            if not state.get("busyCount") and (
                plan.put or plan.pull or plan.moves or plan.remove_here or plan.remove_there
            ):
                send(phase="syncing", skipped=len(plan.skipped), deferredConflicts=len(plan.deferred_conflicts))

        send()
        worker = sync.Sync(args, folder, before_apply=check_plan, checkpoint=checkpoint,
                           batch_small=config["personal"] is True)
        failures = 0
        watched = False
        probes = 0
        while not stopped():
            try:
                with contextlib.closing(astra.Gateway.session(origin, token)) as api:
                    api.read_attempts = 1
                    api.read_timeout = 12
                    result = worker.once(api, probe=probes > 0)
                if result is None:
                    probes -= 1
                else:
                    # A missing event (even a silently dead watch) can skip at
                    # most three scans. Keep checking access and head each tick.
                    busy = set(result.get("busy", ()))
                    probes = 3 if watched and not busy and quiet(result) else 0
                    # A busy child also postpones removal of its parents.
                    held = busy | {p for child in busy for p in sync.ancestors(child)}
                    pending = {p: mark for p, mark in approved_here.items() if p in held}
                    check_deletions = bool(pending)
                    send(phase="retrying" if busy else "ready", commit=result["commit"],
                         skipped=len(result["skipped"]) - len(busy),
                         deferredConflicts=len(set(result["deferred_conflicts"]) - busy),
                         conflicts=state["conflicts"] + len(result["conflicts"]),
                         **({"busyCount": len(busy)} if busy else {}))
                failures = 0
            except (astra.Conflict, astra.Interrupted):
                probes = 0
                failures = min(failures + 1, 4)
                # Earlier files in this pass may already have committed.
                # Sync.pin only comes from a verified tree or an acknowledged
                # branch update, so the browser can follow that revision.
                send(phase="retrying", commit=getattr(worker, "pin", None) or state["commit"])
            except Paused as exc:
                if str(exc) == "stopping":
                    return
                send(phase=str(exc))
                return
            except sync.HistoryChanged:
                send(phase="history")
                return
            except (astra.Error, OSError, sqlite3.Error, ValueError, KeyError, TypeError) as exc:
                send(phase="space" if getattr(exc, "errno", None) == errno.ENOSPC else "blocked")
                return
            if parent != os.getppid():
                return
            # The protected open-file probe itself emits filesystem events.
            # Avoid a cycle of immediate retries while an editor holds a file.
            if failures or notify_fd is None or state.get("busyCount"):
                stop.wait(min(30, interval * 2**failures))
            elif not stopped() and select.select([notify_fd], [], [], interval)[0]:
                # One byte wakes a complete scan, regardless of how many paths
                # changed. Give atomic saves a moment to finish. Never interrupt
                # a network retry backoff in response to local activity.
                signals = os.read(notify_fd, 4096)
                if not signals:
                    return
                # 1 = change, 2 = watcher started, 0 = watcher lost. Loss
                # wins a coalesced batch. Every signal forces a complete scan.
                probes = 0
                if b"\x00" in signals:
                    watched = False
                elif b"\x02" in signals and config.get("quietPolling") is True:
                    watched = True
                stop.wait(0.12)


def main():
    if os.geteuid() == 0 or os.getuid() != os.geteuid():
        raise PermissionError("Use a standard user account")
    os.umask(0o077)
    parent = os.getppid()
    stop = threading.Event()
    for name in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(name, lambda *_: stop.set())
    config = json.loads(sys.stdin.buffer.readline(32768))

    def report(message):
        data = json.dumps(message, ensure_ascii=False, separators=(",", ":"))
        sys.stdout.buffer.write(data.encode("utf-8") + b"\n")
        sys.stdout.buffer.flush()

    run(config, Path.home(), stop, parent, report,
        notify_fd=sys.stdin.fileno() if config.get("notifyChanges") is True else None)


if __name__ == "__main__":
    try:
        main()
    except Exception:  # noqa: BLE001 - never send paths or credentials to the desktop log
        sys.exit("Could not open the offline folder.")
