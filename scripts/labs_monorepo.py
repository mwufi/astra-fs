#!/usr/bin/env python3
"""Synthetic v1 live Linux monorepo lab. Requires Git, cc, FUSE 3 and DRIFT_BIN."""

from __future__ import annotations

import argparse
import contextlib
import errno
import json
import multiprocessing
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
from test_astra_mount import Mount, live


def run(env, *cmd, timeout=90):
    p = subprocess.run(cmd, env=env, capture_output=True, timeout=timeout)
    if p.returncode:
        raise RuntimeError(f"{Path(cmd[0]).name} exited {p.returncode}: {p.stderr.decode()[-500:]}")
    return p.stdout.decode()


def environment(tmp):
    # Never use a real checkout, developer configuration, hooks or credentials.
    return dict(PATH=os.environ["PATH"], LANG="C", HOME=str(tmp), TMPDIR=str(tmp),
                GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0",
                GIT_AUTHOR_NAME="fixture", GIT_AUTHOR_EMAIL="fixture@example.invalid",
                GIT_COMMITTER_NAME="fixture", GIT_COMMITTER_EMAIL="fixture@example.invalid",
                GIT_AUTHOR_DATE="1700000000 +0000", GIT_COMMITTER_DATE="1700000000 +0000")


def git(env, work, *args, meta=None):
    options = ["--git-dir", meta, "--work-tree", work] if meta else []
    return run(env, "git", "-c", "core.hooksPath=/dev/null", "-c", "gc.auto=0",
               "-C", work, *options, *args)


@contextlib.contextmanager
def sandbox():
    lab = Mount()
    try:
        lab.setUp()
        yield lab
    finally:
        lab.doCleanups()


def dotgit():
    """Report the first failure of a minimal on-volume repository separately."""
    results = {}
    with sandbox() as lab:
        env = environment(lab.root)
        with lab.kernel() as point:
            work = point / "work"
            run(env, sys.executable, "-IB", "-c",
                "import pathlib,sys; p=pathlib.Path(sys.argv[1]); p.mkdir(); (p/'note').write_text('ok')",
                work)
            for step, cmd in [
                ("init", ["init", "-q", "--template=", "-b", "main"]),
                ("add", ["add", "note"]), ("commit", ["commit", "-qm", "fixture"]),
                ("status", ["status", "--porcelain"]),
            ]:
                try:
                    out = git(env, work, *cmd)
                    if step == "status" and out:
                        raise RuntimeError(f"unexpected status {out!r}")
                    results[step] = "ok"
                except (RuntimeError, subprocess.TimeoutExpired) as exc:
                    results[step] = str(exc).replace(str(point), "<mount>")
                    break
        tree = lab.lab.api.tree("shots")
        results["published_git_files"] = sum(
            row["path"].startswith("work/.git/") and row["kind"] == "file"
            for row in tree["entries"]
        )
        try:
            live.astra.select(tree, ["work"], 1 << 20)
            results["sparse_export"] = "accepted"
        except live.astra.Error as exc:
            results["sparse_export"] = str(exc)
        if results.get("status") == "ok":
            with lab.kernel() as cold:
                try:
                    git(env, cold / "work", "fsck", "--full", "--strict", "--no-progress")
                    data = git(env, cold / "work", "show", "HEAD:note")
                    check(data == "ok", "committed blob differs after remount")
                    results["reopen"] = "ok"
                except (AssertionError, RuntimeError, subprocess.TimeoutExpired) as exc:
                    results["reopen"] = str(exc).replace(str(cold), "<mount>")
    return results


HEADER = "packages/pkg00/include/api.h"
PEER = "packages/pkg17/README.md"
EDIT = b"#define VALUE 42\n"
REMOTE = b"# pkg17\nIndependent peer revision\n"
COUNTERS = ("file_bytes", "ranges", "whole_files", "upload_bytes", "patch_bytes")


def fixture():
    files = {".gitignore": b"out/\n", ".gitattributes": b"*.c text eol=lf\n"}
    for n in range(32):
        pkg = f"packages/pkg{n:02d}"
        files[pkg + "/README.md"] = f"# pkg{n:02d}\n".encode()
        files[pkg + "/package.json"] = json.dumps({"name": f"pkg{n:02d}", "version": "1.0.0"}).encode()
        files[pkg + "/include/api.h"] = f"#define VALUE {41+n}\n".encode()
        files[pkg + "/src/main.c"] = (
            b'#include "api.h"\n#include <stdio.h>\nint main(void){printf("%d\\n", VALUE);return 0;}\n'
        )
        for j in range(14):
            files[f"{pkg}/src/unit{j}.c"] = f"int unit{j}(void){{return {n+j};}}\n".encode()
            files[f"{pkg}/tests/case{j}.c"] = (
                f"int unit{j}(void); int main(void){{return unit{j}()!={n+j};}}\n"
            ).encode()
    return files


def check(ok, detail):
    if not ok:
        raise AssertionError(detail)


def wait(predicate):
    end = time.monotonic() + 40
    while not predicate():
        if time.monotonic() > end:
            raise TimeoutError("peer did not converge within 40 s")
        time.sleep(0.05)


def drift(env, root, *args):
    return run(env, os.environ["DRIFT_BIN"], "--store", root / "objects", *args)


def workload(root, work, meta, url, output, phase):
    # Only this process touches the mount. The parent serves the gateway.
    env = environment(root)
    files = fixture()
    api = live.astra.Gateway(url, root / "tokens/agent.token") if url else None
    base = api.head("shots") if api else None
    rows = []

    def stage(name, fn):
        before = api.json("meter") if api else {}
        start = time.perf_counter_ns()
        value = fn()
        elapsed = (time.perf_counter_ns() - start) / 1e6
        after = api.json("meter") if api else {}
        row = dict(step=name, ms=round(elapsed, 2))
        row.update({k: after.get(k, 0) - before.get(k, 0) for k in COUNTERS})
        rows.append(row)
        print("live" if api else "local", name, row["ms"], file=sys.stderr, flush=True)
        return value

    def g(*cmd):
        return git(env, work, *cmd, meta=meta)

    def metadata():
        found = {}
        for folder, _, names in os.walk(work):
            for name in names:
                p = Path(folder) / name
                found[str(p.relative_to(work))] = p.lstat().st_size
        check(found == {k: len(v) for k, v in files.items()}, "metadata mismatch")

    def build():
        pkg = work / "packages/pkg00"
        binary = root / "example"
        run(env, "cc", "-std=c11", "-I", pkg / "include", pkg / "src/main.c", "-o", binary)
        return run(env, binary).strip()

    def status():
        return g("status", "--porcelain=v1", "--untracked-files=all")

    def edit():
        with (work / HEADER).open("r+b", buffering=0) as f:
            check(f.write(EDIT) == len(EDIT), "short edit")
            os.fsync(f.fileno())
        check((work / HEADER).read_bytes() == EDIT, "dirty readback")

    def commit():
        g("add", "--", HEADER)
        g("commit", "-qm", "Edit package zero")
        check(g("branch", "--show-current").strip() == "topic", "wrong branch")
        check(not status(), "status dirty after commit")
        return g("rev-parse", "HEAD^{tree}").strip()

    def peer():
        path = work / PEER
        other = root / "peer"
        other.write_bytes(REMOTE)
        with path.open("r+b", buffering=0) as stale:
            if api:
                pin = api.head("shots")
                drift(env, root, "replace", "work/" + PEER, other, "-b", "shots", "--base", pin)
                wait(lambda: path.read_bytes() == REMOTE)
                try:
                    api.json("apply", dict(branch="shots", base=pin, message="stale",
                             ops=[dict(op="mkdir", path="work/stale")]), repeat=False)
                except live.astra.Conflict:
                    pass
                else:
                    raise AssertionError("stale branch base accepted")
                try:
                    os.pwrite(stale.fileno(), b"!", 0)
                except OSError as exc:
                    check(exc.errno == errno.ESTALE, f"stale write errno {exc.errno}")
                else:
                    raise AssertionError("stale open writer accepted")
            else:
                os.replace(other, path)
                check(os.pwrite(stale.fileno(), b"!", 0) == 1, "retired inode not writable")
            check(path.read_bytes() == REMOTE, "stale writer damaged peer")

    if phase != "git":
        for temp in ("first", "repeat"):
            stage("metadata_" + temp, metadata)
        for temp in ("first", "repeat"):
            check(stage("build_" + temp, build) == "41", "baseline executable")
    if phase == "scan":
        api.close()
        output.write_text(json.dumps(dict(rows=rows, base=base)))
        return
    g("read-tree", "HEAD")
    for temp in ("first", "repeat"):
        result = stage("status_" + temp, status)
        check(not result, f"unexpected clean status {result[:200]!r}")
    stage("branch", lambda: g("switch", "-qc", "topic"))
    stage("edit_fsync", edit)
    check(stage("status_edited", status) == f" M {HEADER}\n", "Git missed edit")
    check(stage("rebuild", build) == "42", "wrong rebuilt executable")
    tree = stage("commit", commit)
    if api:
        stage("wait_publication", lambda: wait(lambda: api.head("shots") != base))
        check(drift(env, root, "cat", api.head("shots"), "work/" + HEADER).encode() == EDIT,
              "published edit mismatch")
    stage("peer_replace", peer)
    check(stage("status_peer", status) == f" M {PEER}\n", "Git missed peer change")
    if api:
        api.close()
    output.write_text(json.dumps(dict(tree=tree, rows=rows)))


def exercise(lab, work, meta, phase="local"):
    output = meta.parent / (meta.name + ".json")
    url = lab.env["ASTRA_URL"] if phase != "local" else None
    worker = multiprocessing.get_context("spawn").Process(
        target=workload, args=(lab.root, work, meta, url, output, phase))
    worker.start()
    worker.join(200)
    if worker.is_alive():
        worker.kill()
        worker.join()
        raise TimeoutError("workload timed out")
    check(worker.exitcode == 0, "workload failed")
    return json.loads(output.read_text())


def verify(folder, expected):
    found, dirs = {}, set()
    for p in folder.rglob("*"):
        check(not p.is_symlink(), "unexpected symbolic link")
        name = str(p.relative_to(folder))
        if p.is_dir():
            dirs.add(name)
        else:
            found[name] = p.read_bytes()
    parents = {str(d) for path in expected for d in Path(path).parents} - {"."}
    check(found == expected and dirs == parents, "final tree differs from expected names or contents")


def trial():
    with sandbox() as lab:
        root = lab.root
        env = environment(root)
        source = root / "source"
        tree = source / "work"
        files = fixture()
        for path, data in files.items():
            p = tree / path
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)
        seed = root / "seed.git"
        git(env, tree, "init", "-q", "--template=", "-b", "main", meta=seed)
        git(env, tree, "add", "-A", meta=seed)
        git(env, tree, "commit", "-qm", "Synthetic package fixture", meta=seed)
        (seed / "index").unlink()
        local, live_meta = root / "local.git", root / "live.git"
        shutil.copytree(seed, local)
        shutil.copytree(seed, live_meta)
        drift(env, root, "push", source, "-b", "shots", "--base", lab.lab.main)
        expected = files | {HEADER: EDIT, PEER: REMOTE}
        baseline = exercise(lab, tree, local)
        verify(tree, expected)
        start = time.perf_counter_ns()
        with lab.kernel() as point:
            ready = (time.perf_counter_ns() - start) / 1e6
            scan = exercise(lab, point / "work", live_meta, "scan")
        # No pages from the build can warm the initial Git status pass.
        with lab.kernel() as point:
            mounted = exercise(lab, point / "work", live_meta, "git")
        # A new daemon has no read pages. Keep just the local Git repository
        # and its refreshed index, including the expected unstaged peer edit.
        with lab.kernel() as point:
            before = lab.lab.meter()
            start = time.perf_counter_ns()
            out = git(env, point / "work", "status", "--porcelain=v1", "--untracked-files=all",
                      meta=live_meta)
            elapsed = (time.perf_counter_ns() - start) / 1e6
            after = lab.lab.meter()
            check(out == f" M {PEER}\n", "unexpected status on remount")
            mounted["rows"].append(dict(step="remount_status", ms=round(elapsed, 2),
                                        **{k: after.get(k, 0) - before.get(k, 0) for k in COUNTERS}))
        git(env, tree, "fsck", "--full", "--strict", "--no-progress", meta=local)
        git(env, tree, "fsck", "--full", "--strict", "--no-progress", meta=live_meta)
        pin = lab.lab.api.head("shots")
        drift(env, root, "checkout", pin, root / "check")
        verify(root / "check/work", expected)
        check(baseline["tree"] == mounted["tree"], "Git trees differ")
        _, body = lab.lab.api.request("GET", "tree?ref=" + scan["base"])
        return dict(files=len(files), source_bytes=sum(map(len, files.values())), tree_bytes=len(body),
                    mount_ms=round(ready, 2), git_tree=mounted["tree"], verified=True,
                    local=baseline["rows"], live=scan["rows"] + mounted["rows"], meter=lab.lab.meter())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trials", type=int, default=1)
    parser.add_argument("--dotgit", type=int, default=1, help="isolated on-mount Git smoke trials")
    args = parser.parse_args()
    if not os.getenv("DRIFT_BIN") or args.trials < 0 or args.dotgit < 0:
        parser.error("set DRIFT_BIN and choose nonnegative trial counts")
    for _ in range(args.trials):
        print(json.dumps(trial()), flush=True)
    for _ in range(args.dotgit):
        print(json.dumps({"dotgit": dotgit()}), flush=True)


if __name__ == "__main__":
    main()
