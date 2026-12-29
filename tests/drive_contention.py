"""Race live-drive writers with private journals against a disposable loopback gateway."""

from __future__ import annotations

import argparse
import concurrent.futures
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "mac/Drive"), str(ROOT / "scripts"), str(ROOT)]
import astra
import astra_auth
import astra_gateway
from filesystem import FileSystem
from reference.driftfs.repo import Repo


def check(condition, message):
    if not condition:
        raise AssertionError(message)


@contextlib.contextmanager
def service(home, names, binary):
    auth = ["--auth-file", str(home / "users.json"), "--output-dir", str(home / "keys")]
    with contextlib.redirect_stdout(io.StringIO()):
        check(astra_auth.main(["init", *auth]) == 0, "cannot create fixture")
        for name in names:
            check(
                astra_auth.main(["add", "--name", name, "--branch", "main", *auth])
                == 0,
                "cannot issue writer",
            )
    engine = ["--bin", str(binary)] if binary else ["--reference"]
    opts = astra_gateway.options(
        [
            *engine,
            "--auth-file",
            str(home / "users.json"),
            "--init",
            "--port",
            "0",
            "--store",
            str(home / "objects"),
            "--state",
            str(home / "state"),
        ]
    )
    with astra_gateway.serve(opts) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.05,))
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join(5)
            check(not thread.is_alive(), "gateway failed to exit")


def flush(drive, barrier, attempts):
    barrier.wait(30)
    retries = 0
    for retry in range(attempts):
        try:
            if not drive.synchronize(force=True):
                check(
                    drive.status()["pending"] == 0,
                    "early stop with an unacknowledged write",
                )
                return retries
        except (astra.Conflict, astra.Interrupted, BlockingIOError):
            retries += 1
            # Refresh after a branch race, the gateway's patch queue filling, or a lost reply.
            time.sleep(0.01 * (1 + retry % 5))
    raise RuntimeError("writers did not converge within the retry bound")


def snapshot(drive):
    result = {}
    for name, ino in drive.readdir(1):
        size = drive.getattr(ino)["size"]
        check(0 < size < 1024, "unexpected file size")
        result[name] = drive.read(ino, 0, size)
    return result


def trial(home, binary, count, rounds):
    names = [f"editor-{i}" for i in range(count)]
    with (
        service(home, names, binary) as url,
        contextlib.ExitStack() as cleanup,
        concurrent.futures.ThreadPoolExecutor(max_workers=count) as pool,
    ):

        def connect(name, ref="main", *, folder=None):
            token = (home / "keys" / f"{name}.token").read_text().strip()
            session = astra.Gateway.session(url, token)
            cleanup.callback(session.close)
            drive = FileSystem(session, ref, home / (folder or name), delay=0)
            cleanup.callback(drive.close)
            return drive

        clients = [connect(name) for name in names]
        leader = clients[0]
        original = b"untouched"
        target = "shared.txt"
        ino = leader.create(1, target, 0o600, exclusive=True)
        leader.write(ino, 0, original)
        leader.fsync(ino)
        check(leader.synchronize(force=True), "missing initial commit")
        baseline = leader.pin
        expected = {}
        total_retries = 0
        for step in range(rounds):
            contenders = set()
            for name, client in zip(names, clients):
                client.refresh()
                check(client.pin == clients[0].pin, "divergent base revisions")
                label = f"{name}-{step:04d}".encode()
                contenders.add(label)
                # Every editor saves a common file and an unrelated, private result.
                shared = client.lookup(1, target)
                client.write(shared, 0, label)
                client.fsync(shared)
                own = f"{name}-{step:04d}.txt"
                expected[own] = b"private-" + label
                file_id = client.create(1, own, 0o600, exclusive=True)
                client.write(file_id, 0, expected[own])
                client.fsync(file_id)
                check(client.status()["pending"] == 2, "staged files missing")
            # One client loses its memory cache while both edits are still local.
            index = step % count
            clients[index].close()
            clients[index] = connect(names[index])
            check(clients[index].status()["pending"] == 2, "reopen lost a queued edit")
            barrier = threading.Barrier(count)
            jobs = [pool.submit(flush, c, barrier, count * 6) for c in clients]
            total_retries += sum(job.result(timeout=120) for job in jobs)
            for client in clients:
                client.refresh()
                check(
                    client.pin == clients[0].pin, "editors did not reach one revision"
                )
            # Read through a new client, so old local pages cannot pass the check.
            observer = connect("viewer", clients[0].pin, folder=f"audit-{step}")
            with contextlib.closing(observer):
                items = snapshot(observer)
                check(
                    all(row["mode"] == 0o600 for row in observer.entries.values()),
                    "lost private mode while retrying",
                )
            check(
                items.get(target) in contenders, "shared winner is not a current edit"
            )
            check(
                all(items.get(k) == value for k, value in expected.items()),
                "lost prior work",
            )
            new = {k: v for k, v in items.items() if k not in expected and k != target}
            check(len(new) == count - 1, "unexpected number of conflict copies")
            check(all(" (conflict " in k for k in new), "unlabeled conflict copy")
            check(
                {items[target], *new.values()} == contenders,
                "silent overwrite of a writer",
            )
            expected.update(new)
        past = connect("viewer", baseline, folder="pinned")
        check(snapshot(past) == {target: original}, "historical revision changed")
        tip = clients[0].pin
        # One empty root, one seed and one publication per queued edit.
        # Check intermediate revisions too. A later chmod could otherwise
        # conceal an interval in which private data was readable by others.
        expected_commits = 2 + 2 * count * rounds
        repo = Repo(home / "objects")
        revision = tip
        for remaining in range(expected_commits - 1, -1, -1):
            view = repo.snapshot(revision)
            check(all(row["mode"] == 0o600 for path, row in view.entries.items() if path),
                  "a published revision lost the private mode")
            parents = view.commit["parents"]
            check(len(parents) == int(remaining > 0), "unexpected publication count or merge")
            if remaining:
                revision = parents[0]
        history = None
        if binary:
            result = subprocess.run(
                [str(binary), "verify", tip, "--history"],
                env=dict(
                    os.environ,
                    DRIFT_STORE=str(home / "objects"),
                    DRIFT_CACHE=str(home / "audit"),
                ),
                capture_output=True,
                check=True,
                timeout=120,
            )
            verified = json.loads(result.stdout)
            check(
                verified["verified"] == tip,
                "native verification returned a different tip",
            )
            history = verified["commits"]
            check(
                history == expected_commits,
                f"expected {expected_commits} commits, got {history}",
            )
        return {
            "engine": "blood" if binary else "reference",
            "clients": count,
            "rounds": rounds,
            "reopens": rounds,
            "queued_edits": 2 * count * rounds,
            "conflict_copies": (count - 1) * rounds,
            "final_files": len(items),
            "retries": total_retries,
            "pinned_baseline_verified": True,
            "verified_commits": history,
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--clients", type=int, choices=range(2, 9), default=4)
    parser.add_argument("--rounds", type=int, choices=range(1, 33), default=4)
    parser.add_argument(
        "--bin", type=Path, help="trusted Linux drift binary, otherwise Python"
    )
    args = parser.parse_args()
    binary = args.bin.resolve(strict=True) if args.bin else None
    with tempfile.TemporaryDirectory(prefix="astra-writers-") as folder:
        report = trial(Path(folder).resolve(), binary, args.clients, args.rounds)
    print(json.dumps(report, sort_keys=True))


if __name__ == "__main__":
    main()
