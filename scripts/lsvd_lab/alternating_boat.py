"""Run two or three successive Boat matrices and interleave each pair on one disposable VM.

Use trusted full Git pins only. For every adjacent pair of matrices the
supplemental trace runs the previous baseline, the new baseline, the new
candidate and LSVD. All four use the new matrix's harness and fresh stores.
"""

import argparse
import copy
import json
import re
import signal
import tempfile
from pathlib import Path
from types import SimpleNamespace

import alternating_report
import boat
from report import require


def alternate(lab, guest, previous):
    """Run from the focus matrix's work directory after both matrix checks passed."""
    require(previous.parent == lab.output.parent and previous != lab.output, "expected sibling matrices")
    require(re.fullmatch(r"[a-zA-Z0-9_-]+", previous.name), "invalid matrix directory")
    prior = json.loads((previous / "results.json").read_bytes())
    focus = json.loads((lab.output / "results.json").read_bytes())
    script = boat.HERE / "alternating.py"
    lab.call("files", "put", guest, script, f"{lab.work}/lsvd_lab/{script.name}")
    checks = [
        f"echo '{boat.sha256(boat.HERE / name)}  lsvd_lab/{name}' | sha256sum -c -"
        for name in (*boat.HARNESS, "barriers.py", script.name)
    ]
    raw = "alternating-raw.json"
    checks.append(
        "ulimit -c 0; timeout -k 10s 5m env/bin/python -Bu lsvd_lab/alternating.py "
        f"--prior ../{previous.name}/baseline --base baseline --candidate candidate "
        f"--lsvd lsvd/liblsvd.so --output {raw}"
    )
    lab.shell(guest, "\n".join(checks), log="alternating.log", timeout=320)
    result = alternating_report.bind(boat.download(lab, guest, raw), prior, focus)
    stats = alternating_report.summary(result)
    (lab.output / "alternating-checked.json").write_text(json.dumps(result, indent=2) + "\n")
    print(alternating_report.markdown(result, stats), flush=True)


def run(root, matrices, profile):
    """Use a single lifecycle owner and keep the work and data of each build separate."""
    lab = boat.LAB(matrices[-1][1]["candidate"])
    print(f"Results in {lab.output}", flush=True)
    try:
        (guest,) = lab.launch(1)
        lab.call("ssh", guest, f"umask 077; mkdir {lab.work}")
        previous = None
        for name, pins, hashes in matrices:
            stage = copy.copy(lab)
            stage.work = f"{lab.work}/{name}"
            stage.output = lab.output / name
            stage.output.mkdir(mode=0o700)
            options = SimpleNamespace(
                candidate=pins["candidate"],
                rounds=6,
                barriers=True,
                reverse_barriers=True,
                profile=profile,
            )
            boat.execute(stage, guest, root / name, pins, hashes, options)
            if previous:
                alternate(stage, guest, previous)
            previous = stage.output
    finally:
        lab.stop_owned()
        if lab.find_owned():
            raise RuntimeError("a guest remains under this run label")
        print("Guest removed.", flush=True)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument(
        "--new",
        action="store_true",
        required=True,
        help="start and stop one billable, disposable Boat guest",
    )
    cli.add_argument(
        "--pair",
        action="append",
        nargs=2,
        metavar=("BASELINE", "CANDIDATE"),
        type=boat.revision,
        required=True,
    )
    cli.add_argument("--profile", action="store_true", help="replay route diagnostics out of band")
    args = cli.parse_args()
    if len(args.pair) not in (2, 3):
        cli.error("supply two or three --pair arguments")
    for i, (base, candidate) in enumerate(args.pair):
        if base == candidate or (i and args.pair[i - 1][0] in (base, candidate)):
            cli.error("the previous baseline and the next two revisions must be distinct")

    def stop(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    with tempfile.TemporaryDirectory() as staging:
        root = Path(staging)
        matrices = []
        for i, (base, candidate) in enumerate(args.pair):
            name = f"matrix-{i}"
            pins = {"lsvd": boat.LSVD, "baseline": base, "candidate": candidate}
            (root / name).mkdir()
            matrices.append((name, pins, boat.package(root / name, pins)))
        run(root, matrices, args.profile)


if __name__ == "__main__":
    main()
