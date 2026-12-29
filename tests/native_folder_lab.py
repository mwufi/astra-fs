"""Offline npm installation and native Blood/Python folder interoperability lab.

Run with a release drift binary. Only local disposable stores are created.
"""

from __future__ import annotations

import argparse
import contextlib
import gzip
import hashlib
import io
import json
import os
import platform
import shutil
import stat
import statistics
import subprocess
import sys
import tarfile
import tempfile
import time
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from reference.driftfs.layout import key
from reference.driftfs.repo import Repo
from scripts.astra_folder import FolderError, run

PATH = "Projects/node_modules"


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def command(args, cwd, env, status=0):
    result = subprocess.run(args, cwd=cwd, env=env, capture_output=True, timeout=240, check=False)
    if result.returncode != status:
        operation = args[4] if "--stats" in args else Path(args[0]).name
        raise AssertionError(
            f"{operation} exited {result.returncode}, expected {status}: "
            + result.stderr.decode(errors="replace")[-500:]
        )
    return result


def build_packages(root, count, env):
    """Give npm real local tarballs. Every package includes 50 distinct 4 KiB files."""
    project = root / "tree/Projects"
    project.mkdir(parents=True)
    packages = root / "packages"
    packages.mkdir()
    deps = {}
    for i in range(count):
        name, tool = f"@astra-lab/pkg-{i:05}", f"astra-{i:05}"
        filename = packages / f"pkg-{i:05}.tgz"
        deps[name] = "file:../../packages/" + filename.name
        metadata = {"name": name, "version": "1.0.0", "main": "index.js", "bin": {tool: "cli.js"}}
        files = {
            "package.json": json.dumps(metadata),
            "index.js": f"module.exports = {i}\n",
            "cli.js": f"#!/usr/bin/env node\nconsole.log(require('./index')) // {i}\n",
            **{f"src/data-{j}.js": f"module.exports = [{i},{j}]\n" for j in range(47)},
        }
        with (
            filename.open("wb") as raw,
            gzip.GzipFile(fileobj=raw, mode="wb", mtime=0, compresslevel=1) as compressed,
            tarfile.open(fileobj=compressed, mode="w") as package,
        ):
            for rel, text in files.items():
                data = text.encode().ljust(4096)
                header = tarfile.TarInfo("package/" + rel)
                header.size = len(data)
                header.mode = 0o755 if rel == "cli.js" else 0o644
                package.addfile(header, io.BytesIO(data))
    (project / "package.json").write_text(json.dumps({"private": True, "dependencies": deps}))
    command(
        ["npm", "install", "--offline", "--no-audit", "--no-fund", "--ignore-scripts"], project, env
    )
    (project.parent / "keep").write_bytes(b"unrelated workspace data")
    # Both readers also need to verify a nontrivial frame table.
    (project / "node_modules/@astra-lab/pkg-00000/asset.bin").write_bytes(
        hashlib.shake_256(b"astra-native-folder-lab").digest(1 << 20)
    )
    seed = root / "seed"
    (seed / "Projects").mkdir(parents=True)
    for name in ("Projects/package.json", "Projects/package-lock.json", "keep"):
        shutil.copy2(project.parent / name, seed / name)
    return project.parent


def check_node(modules, count, env):
    require(
        os.readlink(modules / ".bin/astra-00000") == "../@astra-lab/pkg-00000/cli.js",
        "link target changed",
    )
    cli = command([modules / ".bin/astra-00000"], modules.parent, env)
    require(cli.stdout == b"0\n", "restored executable returned the wrong value")
    program = """
    for (let i=0; i<Number(process.argv[1]); i++) {
      const id = String(i).padStart(5, '0');
      if (require('@astra-lab/pkg-' + id) !== i) process.exit(2);
      require('node:fs').accessSync('node_modules/.bin/astra-' + id, 1);
    }
    """
    command(["node", "-e", program, str(count)], modules.parent, env)


def signature(root):
    """Independent hash over names, modes, whole files and raw link targets."""
    state = hashlib.sha256()
    for path in [root, *sorted(root.rglob("*"))]:
        info = path.lstat()
        item = [path.relative_to(root).as_posix(), stat.S_IFMT(info.st_mode)]
        if stat.S_ISLNK(info.st_mode):
            item.append(os.readlink(path))
        else:
            item.append(stat.S_IMODE(info.st_mode))
            if stat.S_ISREG(info.st_mode):
                item.append(hashlib.sha256(path.read_bytes()).hexdigest())
        state.update(json.dumps(item).encode())
    return state.hexdigest()


def selected_spans(rows):
    """Calculate physical coverage independently from the native verification report."""
    spans = defaultdict(list)
    for row in rows.values():
        for _, n, pack, start, _, _ in row.get("chunks", ()):
            spans[pack].append((start, start + n))
    count = size = 0
    for runs in spans.values():
        end = -1
        for left, right in sorted(runs):
            if left > end:
                count += 1
            size += max(0, right - max(left, end))
            end = max(end, right)
    return count, size


@contextlib.contextmanager
def damaged_pack(repo, commit):
    loc = repo.snapshot(commit).entry(PATH + "/@astra-lab/pkg-00000/asset.bin")["chunks"][0]
    path = repo.io.store.root / key("packs", loc[2])
    with path.open("r+b", buffering=0) as obj:
        offset = loc[3] + loc[1] // 2
        original = os.pread(obj.fileno(), 1, offset)
        require(os.pwrite(obj.fileno(), bytes([original[0] ^ 1]), offset) == 1, "damage injection")
        try:
            yield
        finally:
            require(os.pwrite(obj.fileno(), original, offset) == 1, "fixture repair")


class Trial:
    def __init__(self, root, binary, env, tree, packages, identity):
        self.root = root
        self.binary = binary
        self.env = env
        self.tree = tree
        self.source = self.tree / PATH
        self.packages = packages
        self.identity = identity
        self.timings = {}
        self.objects = {}
        self.inventory = None

    def native(self, *args, label=None, status=0):
        start = time.monotonic()
        p = command(
            [self.binary, "--store", self.repo.io.store.root, "--stats", *args],
            self.root,
            self.env,
            status,
        )
        if label:
            self.timings[label] = round(time.monotonic() - start, 4)
            self.objects[label] = json.loads(p.stderr.splitlines()[-1])
            require(self.objects[label]["cache_hits"] == 0, "unexpected warm native cache")
        return p.stdout.decode().strip()

    def python(self, action, *, label=None, **fields):
        before = self.repo.io.counts.copy()
        start = time.monotonic()
        response = run(self.repo, {"action": action, "path": PATH, **fields})
        if label:
            self.timings[label] = round(time.monotonic() - start, 4)
            self.objects[label] = dict(self.repo.io.counts - before)
        return response

    def refused(self, action, text, **fields):
        try:
            self.python(action, **fields)
        except FolderError as exc:
            require(text in str(exc), f"unexpected rejection: {exc}")
        else:
            raise AssertionError("accepted " + action)

    def initialize(self, name):
        self.repo = Repo(self.root / name)
        return self.repo.push("main", self.tree.parent / "seed").id

    def check_commit(self, pin, base, label, *, folder=False):
        head = self.repo.snapshot()
        require(head.id == pin and head.commit["parents"] == [base], "expected exactly one commit")
        require(head.read("keep") == b"unrelated workspace data", "unrelated data overwritten")
        verified = json.loads(self.native("verify", pin, "--history", label=label))
        require(verified["verified"] == pin and verified["commits"] == 2, "incomplete history")
        with damaged_pack(self.repo, pin):
            self.native("verify", pin, "--history", status=1)
            self.refused("verify", "Integrity", revision=pin, source=str(self.source))
            if folder:
                self.native("verify-folder", pin, PATH, self.source, status=1)

    def verify_native(self, pin, label, path=PATH):
        local = self.tree / path
        receipt = json.loads(self.native("verify-folder", pin, path, local, label=label))
        require(receipt["verified"] == pin and receipt["path"] == path, "wrong folder receipt")
        rows = {
            name: row
            for name, row in self.repo.snapshot(pin).entries.items()
            if name == path or name.startswith(path + "/")
        }
        expected = (
            self.inventory
            if path == PATH
            else {
                "files": sum(r["kind"] == "file" for r in rows.values()),
                "links": sum(r["kind"] == "link" for r in rows.values()),
                "directories": sum(r["kind"] == "dir" for r in rows.values()),
                "bytes": sum(r.get("size", 0) for r in rows.values()),
            }
        )
        for field in ("files", "bytes", "links", "directories"):
            require(receipt[field] == expected[field], "different folder " + field)
        count, size = selected_spans(rows)
        require(receipt["pack_reads"] == count, "expected one read per connected span")
        require(receipt["pack_bytes"] == size, "incorrect verified pack bytes")
        require(self.objects[label]["puts"] == 0, "verify-folder changed the workspace")
        self.objects[label].update(pack_reads=count, pack_bytes=size)

    def ingest_python(self):
        base = self.initialize("python-store")
        args = {"branch": "main", "source": str(self.source)}
        plan = self.python("plan", label="python_plan", **args)
        require(plan["base"] == base and plan["links"] == self.packages, "plan has wrong inventory")
        require(not self.objects["python_plan"].get("puts"), "plan wrote objects")
        self.inventory = {
            k: plan[k] for k in ("files", "bytes", "directories", "links", "manifest")
        }
        review = dict(args, base=base, manifest=plan["manifest"])
        copied = self.python("import", label="python_import", **review)
        require(self.objects["python_import"]["refs_puts"] == 1, "multiple ref writes")
        self.refused("import", "branch changed", **review)
        pin = copied["commit"]
        self.check_commit(pin, base, "blood_history_after_python")
        out = self.root / "from-python"
        checkout = self.native("checkout", pin, out, label="blood_checkout_after_python")
        require(checkout == pin, "wrong checkout revision")
        self.native("checkout", pin, out, status=1)
        require(signature(out / PATH) == self.identity, "Blood checkout differs from installed npm")
        check_node(out / PATH, self.packages, self.env)

    def capture_blood(self):
        base = self.initialize("blood-store")
        pin = self.native("push", self.tree, "--base", base, label="blood_push_full_tree")
        self.native("push", self.tree, "--base", base, status=3)
        self.check_commit(pin, base, "blood_history_after_blood")
        verified = self.python(
            "verify", label="python_verify_after_blood", revision=pin, source=str(self.source)
        )
        out = self.root / "node_modules"
        restored = self.python(
            "restore", label="python_restore_after_blood", revision=pin, destination=str(out)
        )
        self.refused("restore", "new destination", revision=pin, destination=str(out))
        require(
            verified["manifest"] == restored["manifest"] == self.inventory["manifest"],
            "different manifest across engines",
        )
        require(signature(out) == self.identity, "Python restore differs from installed npm")
        check_node(out, self.packages, self.env)

    def ingest_blood(self):
        base = self.initialize("blood-folder-store")
        args = ["import", self.source, PATH, "--base"]
        pin = self.native(*args, base, label="blood_import_folder")
        self.native(*args, base, status=3)
        self.native(*args, pin, status=1)
        unsafe = self.root / "unsafe"
        unsafe.mkdir()
        (unsafe / "outside").symlink_to("../outside")
        self.native("import", unsafe, "Projects/unsafe", "--base", pin, status=1)
        self.check_commit(pin, base, "blood_history_after_import", folder=True)
        self.verify_native(pin, "blood_verify_folder_after_import")
        # Check byte, mode and target comparisons against a separate fresh restore.
        out = self.root / "recovery/node_modules"
        out.parent.mkdir()
        restored = self.python("restore", revision=pin, destination=str(out))
        require(restored["manifest"] == self.inventory["manifest"], "wrong recovery receipt")
        require(signature(out) == self.identity, "native import changed the npm tree")
        check_node(out, self.packages, self.env)
        self.native("verify-folder", pin, PATH, out)
        file = out / "@astra-lab/pkg-00000/cli.js"
        data, mode = file.read_bytes(), stat.S_IMODE(file.stat().st_mode)
        file.write_bytes(bytes([data[0] ^ 1]) + data[1:])
        self.native("verify-folder", pin, PATH, out, status=1)
        file.write_bytes(data)
        file.chmod(mode ^ 0o100)
        self.native("verify-folder", pin, PATH, out, status=1)
        file.chmod(mode)
        link = out / ".bin/astra-00000"
        link.unlink()
        link.symlink_to("../@astra-lab/pkg-00000/index.js")
        self.native("verify-folder", pin, PATH, out, status=1)
        require(self.repo.head("main")[0] == pin, "verification changed the branch")


def execute(args, root):
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(root),
        "TMPDIR": str(root),
        "npm_config_userconfig": os.devnull,
        "npm_config_cache": str(root / "npm-cache"),
        "npm_config_offline": "true",
        "LANG": "C.UTF-8",
    }
    versions = {
        name: command([name, "--version"], root, env).stdout.decode().strip()
        for name in ("node", "npm")
    }
    help_text = command([args.binary, "--help"], root, env).stdout
    verify_folder = b"verify-folder " in help_text
    native_folders = verify_folder and b"import " in help_text
    if args.native_folders:
        require(native_folders, "this build needs both import and verify-folder commands")
    tree = build_packages(root, args.packages, env)
    identity = signature(tree / PATH)
    check_node(tree / PATH, args.packages, env)
    samples = []
    for _ in range(args.runs):
        with tempfile.TemporaryDirectory(dir=root) as scratch:
            trial = Trial(Path(scratch), args.binary, env, tree, args.packages, identity)
            trial.ingest_python()
            if verify_folder:
                pin = trial.repo.head("main")[0]
                trial.verify_native(pin, "blood_verify_folder_after_python")
                trial.verify_native(pin, "blood_verify_one_package", PATH + "/@astra-lab/pkg-00000")
                trial.native("verify-folder", pin, PATH + "/.bin", trial.source / ".bin", status=1)
            trial.capture_blood()
            if native_folders:
                trial.ingest_blood()
            samples.append(trial.timings)
    require(signature(tree / PATH) == identity, "source changed during the lab")
    median = {
        name: round(statistics.median(row[name] for row in samples), 4) for name in samples[0]
    }
    return {
        "platform": platform.system() + "-" + platform.machine(),
        "python": platform.python_version(),
        **versions,
        "binary_sha256": hashlib.sha256(args.binary.read_bytes()).hexdigest(),
        "inventory": trial.inventory,
        "tree_sha256": identity,
        "packages": args.packages,
        "native_folder_commands": native_folders,
        "verified_selected_spans": verify_folder,
        "median_seconds": median,
        "samples_seconds": samples,
        "last_object_counts": trial.objects,
        "checks": [
            "cold_read",
            "stale_base",
            "fresh_destination",
            "unrelated_data",
            "damaged_origin_both_engines",
            "verify_history",
            "exact_links_and_modes",
            "node_require_all",
            "execute_bin",
            "source_unchanged",
        ],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "binary", nargs="?", type=Path, default=Path(os.getenv("DRIFT_BIN", ROOT / "drift"))
    )
    parser.add_argument("--packages", type=int, default=200)
    parser.add_argument("--runs", type=int, default=1)
    parser.add_argument(
        "--native-folders",
        action="store_true",
        help="require both import and verify-folder commands",
    )
    args = parser.parse_args()
    args.binary = args.binary.resolve(strict=True)
    if args.packages < 1 or args.runs < 1:
        parser.error("--packages and --runs must be positive")
    previous = os.umask(0o077)
    try:
        with tempfile.TemporaryDirectory(prefix="astra-npm-lab-") as temp:
            print(json.dumps(execute(args, Path(temp).resolve()), indent=2))
    finally:
        os.umask(previous)


if __name__ == "__main__":
    main()
