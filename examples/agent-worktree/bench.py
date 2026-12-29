"""Measure local Git sparse path switches backed by a pinned Astra checkout."""

import argparse
import hashlib
import json
import os
import platform
import shutil
import statistics
import subprocess
import tempfile
import time
from pathlib import Path

A, B = "packages/pkg03", "packages/pkg51"
EDIT = f"{A}/src/m17.ts"
IGNORED = "node_modules/local/index.js"


def check(ok, message):
    if not ok:
        raise RuntimeError(message)


def project(src):
    files = {".gitignore": b"node_modules/\n"}
    for i in range(64):
        pkg = f"pkg{i:02}"
        files[f"packages/{pkg}/package.json"] = json.dumps({"name": pkg}).encode()
        for j in range(80):
            body = "export const revision = 0;\n" + "".join(
                f"export function f{i:02}_{j:02}_{k:02}(x: number) {{ return x + {100 + j + k}.5; }}\n"
                for k in range(16)
            )
            files[f"packages/{pkg}/src/m{j:02}.ts"] = body.encode()
    for name, data in files.items():
        p = src / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    for p in [*src.rglob("*"), src]:
        os.utime(p, (1_700_000_000, 1_700_000_000))
    return files


def benchmark(binary, root, trials):
    env = dict(PATH=os.defpath, HOME=str(root), TMPDIR=str(root), GIT_CONFIG_NOSYSTEM="1",
               GIT_CONFIG_GLOBAL=os.devnull, GIT_ALLOW_PROTOCOL="file", GIT_TERMINAL_PROMPT="0")
    git_cmd = ["git", "-c", "core.hooksPath=/dev/null", "-c", "gc.auto=0",
               "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid"]
    samples = {}

    def call(*cmd, label=None, status=0):
        start = time.perf_counter_ns()
        p = subprocess.run(cmd, env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=120)
        ms = (time.perf_counter_ns() - start) / 1e6
        check(p.returncode == status, (label, p.returncode, p.stderr[-500:]))
        if label:
            row = dict(ms=round(ms, 3))
            if cmd[0] == binary and not status:
                row.update(json.loads(p.stderr.splitlines()[-1]))
            samples.setdefault(label, []).append(row)
        return p.stdout

    def drift(*args, **opts):
        return call(binary, "--store", root / "store", "--stats", *args, **opts).decode().strip()

    def git(*args, **opts):
        return call(*git_cmd, "-C", work, "--git-dir", repo, "--work-tree", work, *args, **opts)

    work, repo = root / "source", root / "seed.git"
    files = project(work)
    pin = drift("push", work, label="seed")
    git("init", "-q", "--template=", "-b", "task")
    git("add", "--all")
    git("commit", "-qm", "Generated monorepo")
    shutil.rmtree(work)
    seed = repo

    def selected(package):
        return {s for s in files if s == ".gitignore" or s.startswith(package + "/")}

    def checkout(label, revision, package=None, changed=None):
        dest = job / label
        only = ("--only", ".gitignore", "--only", package) if package else ()
        cache = job / ("cache" if package else "full-cache")
        got = drift("checkout", revision, dest, *only, "--cache", cache, label=label)
        expected = selected(package) if package else set(files)
        dirs = {str(d) for name in expected for d in Path(name).parents if d != Path(".")}
        check(got == revision and {str(p.relative_to(dest)) for p in dest.rglob("*")}
              == expected | dirs, "wrong pin or selection")
        for name in expected:
            data = changed if changed is not None and name == EDIT else files[name]
            check((dest / name).read_bytes() == data, name)
        return dest, expected

    for number in range(trials):
        job = root / f"trial-{number}"
        branch = job.name
        work, repo = job / "work", job / "task.git"
        (work / "packages").mkdir(parents=True)
        (work / IGNORED).parent.mkdir(parents=True)
        (work / IGNORED).write_bytes(b"// local only\n")
        call(*git_cmd, "clone", "-q", "--shared", "--bare", "--template=", seed, repo)
        git("read-tree", "HEAD")  # Full local history and index, no Git file checkout.
        drift("fork", pin, branch)
        status = ("status", "--porcelain=v1", "--untracked-files=all")
        for label, package in (("cold", A), ("switch", B), ("warm", A)):
            dest, expected = checkout(label, pin, package)
            # Hand Git the already verified package. Git retires the previous cone.
            if label == "cold":
                (dest / ".gitignore").rename(work / ".gitignore")
            (dest / package).rename(work / package)
            identities = {s: (work / s).stat() for s in expected}
            git("sparse-checkout", "set", "--cone", package, label=f"cone_{label}")
            check(git(*status, label=f"status_{label}") == b"", "dirty after switch")
            check(git(*status, label=f"repeat_{label}") == b"", "dirty on repeat")
            check(list((work / "packages").iterdir()) == [work / package], "other package present")
            check({p.name for p in work.iterdir()} == {"packages", ".gitignore", "node_modules"},
                  "unexpected worktree files")
            for path, before in identities.items():
                after = (work / path).stat()
                check(os.path.samestat(before, after) and before.st_mtime_ns == after.st_mtime_ns,
                      f"Git replaced {path}")
            tracked = {("H " if name in expected else "S ") + name for name in files}
            check(set(git("ls-files", "-t").decode().splitlines()) == tracked, "wrong sparse index")
            git("check-ignore", "-q", IGNORED)

        change = files[EDIT].replace(b"revision = 0", b"revision = 1")
        (work / EDIT).write_bytes(change)
        check(git(*status, label="dirty") == f" M {EDIT}\n".encode(), "missed edit")
        git("add", "--all", label="stage")
        git("commit", "-qm", "Update one revision", label="commit")
        check(git(*status, label="clean") == b"", "dirty after commit")
        check(git("diff", "--name-only", "HEAD^", "HEAD") == f"{EDIT}\n".encode(), "extra edits")
        check((work / IGNORED).read_bytes() == b"// local only\n", "ignored file altered")
        payload = job / "blob"
        payload.write_bytes(git("cat-file", "blob", f"HEAD:{EDIT}", label="extract"))
        check(payload.read_bytes() == change, "wrong Git blob")
        args = ("replace", EDIT, payload, "-b", branch, "--base", pin)
        tip = drift(*args, label="publish")
        payload.write_bytes(b"stale writer\n")
        drift(*args, status=3, label="stale")
        check(drift("head", branch) == tip and drift("head", "main") == pin, "head moved")
        diff = json.loads(drift("diff", pin, tip, "--json"))
        check(diff == [{"op": "M", "path": EDIT}], "unexpected Astra changes")
        checkout("updated", tip, A, change)
        check(git(*status, label="published_clean") == b"", "dirty after publication")
        checkout("full", pin)  # Control with an independent, empty cache.
        shutil.rmtree(job)

    return dict(platform=f"{platform.system()} {platform.machine()}", python=platform.python_version(),
                git=call("git", "--version").decode().strip(), drift=call(binary, "--version").decode().strip(),
                binary_sha256=hashlib.sha256(binary.read_bytes()).hexdigest(), trials=trials,
                files=len(files), bytes=sum(map(len, files.values())),
                selected_files=len(selected(A)), selected_bytes=sum(len(files[p]) for p in selected(A)),
                edited_file_bytes=len(files[EDIT]),
                median_ms={k: round(statistics.median(s["ms"] for s in v), 3) for k, v in samples.items()},
                samples=samples)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--trials", type=int, default=5)
    args = parser.parse_args()
    if args.trials < 1:
        parser.error("expected a positive trial count")
    os.umask(0o077)
    with tempfile.TemporaryDirectory() as temp:
        result = benchmark(args.binary.resolve(strict=True), Path(temp).resolve(), args.trials)
    print(json.dumps(result, indent=2))
