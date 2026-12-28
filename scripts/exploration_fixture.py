"""Fork concurrent alternatives, check them as data and preserve only each winner in a second store."""

import argparse
import hashlib
import json
import os
import platform
import random
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def rate(index):
    return (17 * index * index + 11 * index + 13) % 1009


def exercise(binary, work, rounds, compare=False):
    env = {k: v for k, v in os.environ.items() if not k.startswith("DRIFT_")}
    release = work / "release"
    stage = work / "stage"
    src = work / "src"
    src.mkdir()
    (src / "rates.json").write_text("[]")
    anchor = random.Random(301).randbytes(64 << 10)
    (src / "anchor").write_bytes(anchor)

    def measured(store, *args):
        result = subprocess.run(
            [binary, "--store", store, "--stats", *args],
            capture_output=True,
            env=env,
            timeout=90,
            check=True,
            text=True,
        )
        return result.stdout.strip(), json.loads(result.stderr.splitlines()[-1])

    def cli(store, *args):
        return measured(store, *args)[0]

    initial = cli(release, "push", src)
    cli(release, "mirror", initial, stage)
    accepted = [initial]
    candidates = {}
    runs = []

    def propose(index, choice, base):
        branch = f"round-{index:02}-choice-{choice}"
        bundle = work / branch
        cli(stage, "fork", base, branch)
        cli(stage, "checkout", base, bundle, "--only", "rates.json")
        policy = bundle / "rates.json"
        require(list(bundle.iterdir()) == [policy], "unexpected files in sparse checkout")
        previous = json.loads(policy.read_text())
        require(previous == [rate(i) for i in range(index)], "wrong proposal base")
        # One trial extends the price table correctly. The other three introduce errors.
        previous.append(rate(index) + (choice + index) % 4)
        value = json.dumps(previous)
        policy.write_text(value)
        candidate = cli(stage, "replace", "rates.json", policy, "-b", branch, "--base", base)
        check = work / (branch + "-test")
        cli(stage, "checkout", candidate, check)
        require((check / "anchor").read_bytes() == anchor, "unrelated data changed")
        actual = (check / "rates.json").read_text()
        require(actual == value, "proposal bytes changed")
        passed = json.loads(actual) == [rate(i) for i in range(index + 1)]
        return candidate, branch, value, passed

    with ThreadPoolExecutor(max_workers=4) as pool:
        for number in range(rounds):
            base = accepted[-1]
            start = time.monotonic()
            jobs = [pool.submit(propose, number, i, base) for i in range(4)]
            batch = [job.result() for job in jobs]
            duration = time.monotonic() - start
            winners = []
            for pin, branch, value, passed in batch:
                require(pin not in candidates, "duplicate child")
                candidates[pin] = (branch, value)
                if passed:
                    winners.append(pin)
            require(len(winners) == 1, "selection was not unique")
            require(cli(release, "head", "main") == base, "proposal moved release")
            in_store = {}
            if compare:
                require(cli(stage, "head", "main") == base, "proposal moved staging main")
                start = time.monotonic()
                moved, counters = measured(stage, "promote", winners[0], "--base", base)
                in_store = dict(
                    in_store_ms=round(1000 * (time.monotonic() - start), 2),
                    in_store=counters,
                )
                require(
                    moved == winners[0] == cli(stage, "head", "main"), "untested commit promoted"
                )
                require((counters["puts"], counters["put_bytes"]) == (1, 64), "extra writes")
                require(cli(release, "head", "main") == base, "wrong store changed")
            start = time.monotonic()
            result, stats = measured(stage, "mirror", winners[0], release, "--base", base)
            promotion = time.monotonic() - start
            require(json.loads(result)["mirrored"] == winners[0], "wrong commit copied")
            require(cli(release, "head", "main") == winners[0], "wrong release")
            accepted.append(winners[0])
            runs.append(
                dict(
                    round=number + 1,
                    proposal_group_ms=round(1000 * duration, 2),
                    promotion_ms=round(1000 * promotion, 2),
                    promotion=stats,
                    **in_store,
                )
            )

    history = json.loads(cli(release, "log", "main", "-n", str(rounds + 2), "--json"))
    require([row["id"] for row in history] == accepted[::-1], "unexpected release history")
    require(json.loads(cli(release, "branches")) == ["main"], "leaked proposal branch")
    if compare:
        reviewed = json.loads(cli(stage, "log", "main", "-n", str(rounds + 2), "--json"))
        require(reviewed == history, "different approved histories")
    require(
        json.loads(cli(release, "verify", "main", "--history"))["commits"] == rounds + 1,
        "unexpected ancestry",
    )
    discarded = set(candidates).difference(accepted)
    require(len(discarded) == 3 * rounds, "missing rejected proposal")
    for pin, (name, value) in candidates.items():
        require(cli(stage, "head", name) == pin, "proposal moved")
        require(cli(stage, "cat", pin, "rates.json") == value, "unrecoverable proposal")
    counts = {}
    for role, store, size in [("release", release, rounds + 1), ("stage", stage, rounds * 4 + 1)]:
        audit = json.loads(cli(store, "audit", "--inventory"))
        require(audit["reachable"]["commits"] == size, "wrong commit count")
        require(not any(audit["unreferenced"].values()), "unexpected detached objects")
        counts[role] = dict(
            branches=len(audit["heads"]),
            reachable=audit["reachable"],
            unreferenced=audit["unreferenced"],
        )
    # Confirm a restore from the release with the other store out of the way.
    stage.rename(work / "unavailable")
    dest = work / "restored"
    cli(release, "checkout", "main", dest)
    require((dest / "anchor").read_bytes() == anchor, "missing anchor")
    require(
        json.loads((dest / "rates.json").read_text()) == [rate(i) for i in range(rounds)],
        "failed cold restore",
    )
    return dict(
        binary_sha256=hashlib.sha256(binary.read_bytes()).hexdigest(),
        kernel=platform.release(),
        arch=platform.machine(),
        rounds=rounds,
        parallel_proposals=4,
        proposals=len(candidates),
        accepted=rounds,
        rejected_and_recovered=len(discarded),
        anchor_bytes=len(anchor),
        cold_restore=True,
        inventory=counts,
        stats="Synthetic four-way table extension. No model inference. Directory stores, "
        "no disk cache. Promotion counts mirror operations across both stores. In comparison mode "
        "in_store measures promote of the same ID on staging main first. "
        "Group time includes fork through full checkout and test.",
        trials=runs,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--rounds", type=int, default=25)
    parser.add_argument(
        "--compare", action="store_true", help="also measure 0.4 in-store promotion"
    )
    args = parser.parse_args()
    if not 1 <= args.rounds <= 64:
        parser.error("choose 1..64 rounds")
    with tempfile.TemporaryDirectory() as tmp:
        result = exercise(args.binary.resolve(strict=True), Path(tmp), args.rounds, args.compare)
        print(json.dumps(result, indent=2))
