"""Compare the Mac drive or a scratch directory with a native temporary filesystem."""

from __future__ import annotations

import argparse
import json
import os
import sys
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cases
from backends import pair


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--path", type=Path, help="create temporary children of this scratch directory")
    parser.add_argument("--seed", type=int, default=2728)
    parser.add_argument("--steps", type=int, default=128, help="number of random steps (1-10000)")
    parser.add_argument("--strict", action="store_true", help="fail on known drive gaps too")
    parser.add_argument("--json", action="store_true", help="emit one JSON report")
    tests = {
        "rename": cases.rename,
        "directories": cases.directories,
        "errors": cases.errors,
        "truncate": cases.truncate,
        "fsync": cases.fsync,
        "open-move": lambda t: cases.retained(t, "move"),
        "open-replace": lambda t: cases.retained(t, "replace"),
        "open-unlink": lambda t: cases.retained(t, "unlink"),
        "negative-truncate": cases.negative_truncate,
        "mtime": cases.timestamp,
        "hardlink": lambda t: cases.links(t, False),
        "symlink": lambda t: cases.links(t, True),
        "normalized-name": cases.normalized_name,
        "random": lambda t: cases.randomized(t, args.seed, args.steps),
    }
    parser.add_argument("--case", choices=tests, action="append", help="repeat to select multiple cases")
    args = parser.parse_args()
    if not 1 <= args.steps <= 10000:
        parser.error("--steps must be in 1..10000")
    if args.path is not None and not args.path.is_dir():
        parser.error("--path must be an existing scratch directory")
    os.umask(0o077)
    target = "path" if args.path is not None else "mac/Drive/filesystem.py FileSystem"
    if not args.json:
        print(f"target={target} seed={args.seed} steps={args.steps}", flush=True)
    rows = []
    for name in args.case or tests:
        row = {"case": name, "status": "PASS"}
        trial = None
        try:
            with pair(args.path) as (oracle, subject):
                trial = cases.Trial(oracle, subject)
                tests[name](trial)
        except cases.Gap as exc:
            row.update(status="GAP", detail=str(exc))
        except Exception as exc:
            step = trial.step if trial else "setup"
            row.update(status="FAIL", detail=f"{step}, {type(exc).__name__} {exc}")
            traceback.print_exc()
        if trial and name == "random":
            row["operations"] = dict(trial.counts)
        rows.append(row)
        if not args.json:
            print(f"{row['status']} {name} {row.get('detail', '')}".rstrip(), flush=True)
            if "operations" in row:
                print(row["operations"])
    totals = {s: sum(row["status"] == s for row in rows) for s in ("PASS", "GAP", "FAIL")}
    if args.json:
        print(json.dumps(dict(target=target, seed=args.seed, steps=args.steps, strict=args.strict,
                              cases=rows, totals=totals), indent=2))
    else:
        print(" ".join(f"{k}={v}" for k, v in totals.items()))
    return 1 if totals["FAIL"] or (args.strict and totals["GAP"]) else 0


if __name__ == "__main__":
    sys.exit(main())
