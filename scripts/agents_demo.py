"""Publish independent headers from concurrent workspaces, merge and run the result."""

import argparse
import concurrent.futures
import json
import os
import subprocess
import tempfile
import time
from pathlib import Path
from threading import Barrier


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def exercise(binary, count, work):
    binary = Path(binary).resolve(strict=True)
    env = dict(os.environ, DRIFT_STORE=str(work / "store"))
    env.pop("DRIFT_CACHE", None)
    src = work / "src"
    src.mkdir()
    names = [f"part{i:02}" for i in range(1, count + 1)]
    includes = []
    for name in names:
        (src / name).mkdir()
        (src / name / "value.h").write_text(f"#define {name} 0\n")
        includes.append(f'#include "{name}/value.h"\n')
    (src / "main.c").write_text(
        "#include <stdio.h>\n"
        + "".join(includes)
        + 'int main(void) { printf("%d\\n", '
        + " + ".join(names)
        + "); return 0; }\n"
    )

    def command(*args):
        return subprocess.run(
            [binary, *args], env=env, text=True, check=False, timeout=60, capture_output=True
        )

    def cli(*args):
        p = command(*args)
        require(p.returncode == 0, f"{args}: {p.stderr}")
        return p.stdout.strip()

    base = cli("push", src, "-m", "Start all modules at zero")

    def propose(name):
        cli("fork", base, name)
        bundle = work / name
        cli("checkout", base, bundle, "--only", name)
        require(list(bundle.iterdir()) == [bundle / name], "sparse checkout escaped its scope")
        number = int(name[4:])
        header = f"#define {name} {number}\n"
        (bundle / name / "value.h").write_text(header)
        (bundle / "note").write_text(f"from {name}\n")
        manifest = bundle / "ops.json"
        manifest.write_text(
            json.dumps(
                {
                    "v": 1,
                    "ops": [
                        {"op": "replace", "path": name + "/value.h", "source": name + "/value.h"},
                        {"op": "create", "path": name + "/note", "source": "note"},
                    ],
                }
            )
        )
        proposed = cli("apply", manifest, "-b", name, "--base", base, "-m", f"Implement {name}")
        require(cli("cat", proposed, name + "/value.h") == header.strip(), "bad candidate")
        return proposed

    workers = min(8, count)
    gate = Barrier(workers, timeout=45)
    with concurrent.futures.ThreadPoolExecutor(workers) as pool:
        candidates = dict(zip(names, pool.map(propose, names)))
        require(cli("head", "main") == base, "proposal changed the destination")

        def integrate(name):
            for attempt in range(count + 1):
                before = cli("head", "main")
                args = ("merge", candidates[name], "--base", before, "--allow-path", name)
                preview = command(*args, "--dry-run")
                plan = json.loads(preview.stdout)
                if preview.returncode == 3 and plan["status"] == "stale":
                    continue
                require(preview.returncode == 0 and plan["status"] == "clean", preview.stderr)
                if not attempt and name in names[:workers]:
                    gate.wait()  # All first attempts deliberately share one base.
                outcome = command(*args)
                if outcome.returncode == 0:
                    return outcome.stdout.strip(), attempt
                require(
                    outcome.returncode == 3 and cli("head", "main") != before,
                    f"unexpected conflict: {outcome.stderr}",
                )
            raise RuntimeError("bounded integration retries exhausted")

        start = time.monotonic()
        accepted = list(pool.map(integrate, names))
        parallel_seconds = time.monotonic() - start
    tip = cli("head", "main")
    log = json.loads(cli("log", tip, "--json", "-n", str(count + 2)))
    require([row["id"] for row in log[-1:]] == [base], "oldest revision missing")
    require(
        {row["id"] for row in log[:-1]} == {value for value, _ in accepted},
        "missing acknowledged integration",
    )
    require(
        len(log) == count + 1
        and {row["parents"][1] for row in log[:-1]} == set(candidates.values()),
        "missing or repeated proposal",
    )
    cursor = base
    published = []
    while cursor != tip:
        page = json.loads(cli("changes", tip, "--since", cursor, "-n", "3"))
        require(cursor != page["cursor"], "cursor stalled")
        published.extend(c["id"] for c in page["commits"])
        cursor = page["cursor"]
    require(published == [row["id"] for row in log[-2::-1]], "feed skipped a commit")
    audit = json.loads(cli("audit", "--inventory"))
    require(audit["reachable"]["commits"] == 2 * count + 1, "history lost a commit")
    cli("fork", base, "integrated")
    manifest = work / "plan.json"
    manifest.write_text(
        json.dumps(
            {
                "v": 1,
                "proposals": [
                    {"id": revision, "paths": [name]} for name, revision in candidates.items()
                ],
            }
        )
    )
    args = ("integrate", manifest, "--base", base, "-b", "integrated")
    start = time.monotonic()
    preview = json.loads(cli(*args, "--dry-run"))
    require(
        preview["status"] == "clean" and len(preview["changes"]) == 2 * count,
        "batch preview incomplete",
    )
    batch = cli(*args)
    batch_seconds = time.monotonic() - start
    require(cli("head", "integrated") == batch, "batch publication missing")
    require(cli("diff", tip, batch) == "", "batch content differs from individual merges")
    history = json.loads(cli("verify", batch, "--history"))
    require(history["commits"] == 2 * count + 1, "batch did not retain all proposals")
    restored = work / "restored"
    cli("checkout", batch, restored)
    for name in names:
        require((restored / name / "note").read_text() == f"from {name}\n", "wrong batch note")
        require(
            (restored / name / "value.h").read_bytes()
            == (work / name / name / "value.h").read_bytes(),
            "wrong batch content",
        )
    program = work / "program"
    subprocess.run(
        [os.environ.get("CC", "cc"), "main.c", "-o", program], cwd=restored, check=True, timeout=30
    )
    value = int(subprocess.check_output([program], timeout=5))
    require(value == sum(range(1, count + 1)), "incorrect compiled result")
    return {
        "agents": count,
        "concurrent_workers": workers,
        "proposals": len(candidates),
        "acknowledged_merges": len(accepted),
        "stale_retries": sum(n for _, n in accepted),
        "independent_seconds": round(parallel_seconds, 3),
        "batch_seconds": round(batch_seconds, 3),
        "batch_verified_commits": history["commits"],
        "verified_commits": audit["reachable"]["commits"],
        "program_output": value,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary")
    parser.add_argument("--agents", type=int, default=8)
    opts = parser.parse_args()
    if not 2 <= opts.agents <= 64:
        parser.error("choose 2 through 64 workspaces")
    with tempfile.TemporaryDirectory() as tmp:
        print(json.dumps(exercise(opts.binary, opts.agents, Path(tmp))))
