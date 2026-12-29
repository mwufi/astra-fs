#!/usr/bin/env python3
"""Compare two trusted Astra revisions with pinned LSVD on one disposable Boat VM."""

import argparse
import hashlib
import io
import json
import os
import re
import runpy
import signal
import subprocess
import tarfile
import tempfile
from pathlib import Path

import report
import sync_report

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
LAB = runpy.run_path(str(ROOT / "scripts/boat-lab.py"))["Lab"]
BASELINE = "52441c9527d3200854b5ed26dea161d0cd575314"
LSVD = report.LSVD
UPSTREAM = "https://github.com/CCI-MOC/lsvd-rbd.git"
HARNESS = (
    "build-lsvd.sh", "setup.sh", "volume.py", "workload.py",
    "driver.py", "guest.py", "profile_drive.py", "recovery.py",
)


def revision(value):
    if not re.fullmatch(r"[a-f0-9]{40}", value):
        raise argparse.ArgumentTypeError("expected a complete trusted Git SHA-1")
    return value


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def package(directory, commits):
    """Use only immutable Git archives and explicitly named benchmark scripts."""
    upstream = directory / "upstream"
    subprocess.run(["git", "init", "-q", upstream], check=True, timeout=30)
    subprocess.run(
        ["git", "-c", "credential.helper=", "fetch", "-q", "--depth=1", UPSTREAM, LSVD],
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"}, cwd=upstream, check=True, timeout=120,
    )
    for label, pin in commits.items():
        filters = ["--", "src"] if label == "lsvd" else []
        path = directory / (label + ".tar")
        subprocess.run(
            ["git", "archive", "--format=tar", f"--output={path}", revision(pin), *filters],
            cwd=upstream if label == "lsvd" else ROOT, check=True, timeout=60,
        )
        if path.stat().st_size > 16 << 20:
            raise RuntimeError("source export exceeds the 16 MiB lab limit")
    with tarfile.open(directory / "harness.tar", "w", format=tarfile.USTAR_FORMAT) as archive:
        for name in HARNESS:
            file = HERE / name
            if file.is_symlink() or not file.is_file():
                raise ValueError("expected a regular benchmark script")
            data = file.read_bytes()
            member = tarfile.TarInfo("lsvd_lab/" + name)
            member.size = len(data)
            member.mode = 0o600
            archive.addfile(member, io.BytesIO(data))
    return {name: sha256(directory / (name + ".tar")) for name in (*commits, "harness")}


def download(lab, guest, name):
    path = lab.output / name
    lab.call("files", "get", guest, f"{lab.work}/{name}", path)
    if sha256(path) != lab.shell(guest, f"sha256sum {name}").split()[0].decode():
        raise RuntimeError(f"transfer failed for {name}")
    return json.loads(path.read_bytes())


def sync_probe(lab, guest, commits, hashes, digest, *, reverse=False):
    suffix = "-reverse" if reverse else ""
    labels = [label for label in commits if label != "lsvd"]
    if reverse:
        labels.reverse()
        commits = {**commits, "baseline": commits["candidate"], "candidate": commits["baseline"]}
        hashes = {**hashes, "baseline": hashes["candidate"], "candidate": hashes["baseline"]}
    options = f"--base {labels[0]}"
    if len(labels) == 2:
        options += f" --candidate {labels[1]}"
    lab.shell(
        guest, f"echo '{digest}  lsvd_lab/barriers.py' | sha256sum -c -; "
        "ulimit -c 0; timeout -k 10s 6m env/bin/python -u lsvd_lab/barriers.py "
        f"{options} --lsvd lsvd/liblsvd.so --output sync{suffix}.json",
        log=f"barriers{suffix}.log", timeout=390,
    )
    costs = download(lab, guest, f"sync{suffix}.json")
    costs.update(revisions=commits, archive_sha256=hashes, probe_sha256=digest)
    sync_report.validate(costs)
    (lab.output / f"barriers{suffix}.json").write_text(json.dumps(costs, indent=2) + "\n")
    return costs


def execute(lab, guest, directory, commits, hashes, args):
    lab.call("ssh", guest, f"umask 077; mkdir {lab.work}")
    checks = []
    for label, digest in hashes.items():
        name = label + ".tar"
        lab.call("files", "put", guest, directory / name, f"{lab.work}/{name}", timeout=120)
        checks.append(f"echo '{digest}  {name}' | sha256sum -c -")
        if label == "harness":
            checks.append("tar xf harness.tar")
        else:
            checks.append(f'test "$(git get-tar-commit-id < {name})" = {commits[label]}')
            checks.append(f"mkdir {label} && tar xf {name} -C {label}")
    engines = [engine for engine in commits if engine != "lsvd"]
    checks.append("bash lsvd_lab/setup.sh " + " ".join(engines))
    lab.shell(guest, "\n".join(checks), log="build.log", timeout=900)
    for engine in engines:
        lab.shell(
            guest, f'DRIFT_TEST_FUSE=1 DRIFT_BIN="$PWD/{engine}/drift" '
            f'timeout 180 env/bin/python -IB {engine}/tests/test_astra_mount.py',
            log=f"kernel-{engine}.log", timeout=200,
        )
    candidate = "--candidate candidate" if args.candidate else ""
    if args.barriers or args.reverse_barriers:
        script = HERE / "barriers.py"
        digest = sha256(script)
        lab.call("files", "put", guest, script, f"{lab.work}/lsvd_lab/barriers.py")
        costs = sync_probe(lab, guest, commits, hashes, digest)
        print(sync_report.markdown(costs), flush=True)
    lab.shell(
        guest, "ulimit -c 0; timeout -k 10s 25m env/bin/python -u lsvd_lab/guest.py "
        f"--base baseline {candidate} --lsvd lsvd/liblsvd.so --rounds {args.rounds} "
        "--output timed.json", log="trials.log", timeout=1550,
    )
    result = download(lab, guest, "timed.json")
    result.update(revisions=commits, archive_sha256=hashes, rounds=args.rounds)
    result["recovery"] = {}
    for label in engines:
        name = f"recovery-{label}.json"
        lab.shell(
            guest, f"timeout 240 env/bin/python lsvd_lab/recovery.py {label} --output {name}",
            log=f"recovery-{label}.log", timeout=260,
        )
        result["recovery"][label] = download(lab, guest, name)
    report.validate(result)
    (lab.output / "results.json").write_text(json.dumps(result, indent=2) + "\n")
    print(report.markdown(result), flush=True)
    if args.reverse_barriers:
        reverse = sync_probe(lab, guest, commits, hashes, digest, reverse=True)
        print(sync_report.order_check(costs, reverse), flush=True)
    if args.profile:
        for label in engines:
            filename = "profile-" + label + ".json"
            lab.shell(
                guest, f"timeout 240 env/bin/python lsvd_lab/profile_drive.py {label} "
                f"--output {filename}", log=f"profile-{label}.log", timeout=260,
            )
            download(lab, guest, filename)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--new", action="store_true", required=True,
                        help="start and stop one billable, disposable Boat guest")
    parser.add_argument("--baseline", type=revision, default=BASELINE)
    parser.add_argument("--candidate", type=revision)
    parser.add_argument("--rounds", type=int, choices=range(1, 13), default=6)
    parser.add_argument("--profile", action="store_true", help="separate instrumented replay afterward")
    parser.add_argument("--barriers", action="store_true", help="also flush after every write")
    parser.add_argument("--reverse-barriers", action="store_true",
                        help="run --barriers before batches and again after, swapping Astra order")
    args = parser.parse_args()
    if args.reverse_barriers and not args.candidate:
        parser.error("--reverse-barriers requires a candidate revision")
    commits = {"lsvd": LSVD, "baseline": args.baseline}
    if args.candidate:
        commits["candidate"] = args.candidate
    with tempfile.TemporaryDirectory() as tmp:
        hashes = package(Path(tmp), commits)
        lab = LAB(args.candidate or args.baseline)
        print(f"Results in {lab.output}", flush=True)

        def stop(*_):
            raise KeyboardInterrupt

        signal.signal(signal.SIGTERM, stop)
        try:
            guest, = lab.launch(1)
            execute(lab, guest, Path(tmp), commits, hashes, args)
        finally:
            lab.stop_owned()
            if lab.find_owned():
                raise RuntimeError("check boat list for guests with this run label")
            print("Guest removed.", flush=True)


if __name__ == "__main__":
    main()
