"""Run once on each of two Linux machines, against one fresh live_mount.py run.

Writes generated data, branches and coordination objects. Only use a trusted
scratch bucket. No provider credentials or addresses are passed between peers.
"""

import argparse
import contextlib
import errno
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

MOUNT = Path(__file__).resolve().parents[1] / "bridges/mount.py"
BRIDGE = MOUNT.parents[1] / "store/s3_bridge.py"


def require(ok, why):
    if not ok:
        raise RuntimeError(why)


class Peer:
    def __init__(self, role, uri, binary, work):
        match = re.fullmatch(r"s3://([a-z0-9][a-z0-9.-]+)/([\w/-]+/run-[0-9a-f]{32})", uri)
        if not match:
            raise ValueError("pass a fresh store URI printed by live_mount.py --s3-scratch")
        self.bucket, self.prefix = match.groups()
        self.local, self.remote = ("a", "b") if role == "a" else ("b", "a")
        self.s3 = boto3.client(
            "s3",
            config=Config(connect_timeout=5, read_timeout=10, retries={"total_max_attempts": 2}),
        )
        self.binary = Path(binary).resolve(strict=True)
        self.work = work
        self.env = dict(os.environ, DRIFT_STORE=uri, DRIFT_S3_BRIDGE=str(BRIDGE))
        self.env.pop("DRIFT_CACHE", None)
        self.mount_cmd = [sys.executable, MOUNT, "--bin", self.binary, "--store", uri]

    def meet(self, stage, value=None):
        key = f"{self.prefix}/_test/{stage}-"
        self.s3.put_object(
            Bucket=self.bucket,
            Key=key + self.local,
            Body=json.dumps(value).encode(),
            IfNoneMatch="*",
        )
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            try:
                obj = self.s3.get_object(Bucket=self.bucket, Key=key + self.remote)
                with contextlib.closing(obj["Body"]) as body:
                    return json.loads(body.read(2048))
            except ClientError as exc:
                if exc.response["Error"]["Code"] not in ("NoSuchKey", "404"):
                    raise
                time.sleep(0.3)
        raise TimeoutError(f"peer {self.remote} did not complete {stage}")

    def cli(self, *args, expect=0):
        p = subprocess.run([self.binary, *args], env=self.env, timeout=60, capture_output=True)
        require(p.returncode == expect, f"{args}: exit {p.returncode} {p.stderr!r}")
        return p.stdout

    def head(self, ref="main"):
        value = self.cli("head", ref).decode().strip()
        require(re.fullmatch("[0-9a-f]{64}", value), "invalid head")
        return value

    def change(self, data, base):
        path = self.work / "edit"
        path.write_bytes(data)
        return subprocess.run(
            [self.binary, "replace", "header.h", path, "--base", base],
            env=self.env,
            timeout=60,
            capture_output=True,
        )

    @contextlib.contextmanager
    def mounted(self, spool=None):
        target = self.work / "mnt"
        target.mkdir(exist_ok=True)
        cmd = [*self.mount_cmd, "mount", "main", target]
        if spool:
            cmd.extend(["--spool", spool])
        proc = subprocess.Popen(cmd, env=self.env)
        try:
            deadline = time.monotonic() + 30
            while (
                proc.poll() is None and not os.path.ismount(target) and time.monotonic() < deadline
            ):
                time.sleep(0.05)
            require(os.path.ismount(target), "mount failed")
            yield target
            subprocess.run(["fusermount3", "-u", target], check=True, timeout=10)
            status = proc.wait(timeout=45)
            require(status == (3 if spool else 0), f"unexpected mount exit {status}")
        finally:
            if os.path.ismount(target):
                subprocess.run(["fusermount3", "-uz", target], check=True, timeout=10)
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=10)

    def proposals(self, base):
        """Publish concurrently on independent refs, then review exact IDs."""
        branch = "agent-" + self.local
        self.cli("fork", base, branch)
        payload = self.work / "payload"
        payload.write_bytes(self.local.encode() * 4096)
        manifest = self.work / "ops.json"
        manifest.write_text(
            json.dumps(
                {
                    "v": 1,
                    "ops": [
                        {"op": "mkdir", "path": branch},
                        {"op": "create", "path": branch + "/result", "source": "payload"},
                        {"op": "symlink", "path": branch + "/latest", "target": "result"},
                    ],
                }
            )
        )
        own = self.cli("apply", manifest, "-b", branch, "--base", base).decode().strip()
        self.cli("apply", manifest, "-b", branch, "--base", base, expect=3)
        other = self.meet("proposals", own)
        if self.local == "a":
            items = [{"id": own, "paths": ["agent-a"]}, {"id": other, "paths": ["agent-b"]}]
            for item in items:
                args = ("merge", item["id"], "--base", base, "--allow-path", item["paths"][0])
                review = json.loads(self.cli(*args, "--dry-run"))
                require(
                    review["status"] == "clean" and review["incoming"] == item["id"],
                    "unexpected proposal conflict",
                )
            integration = self.work / "integration.json"
            integration.write_text(json.dumps({"v": 1, "proposals": items}))
            self.cli("fork", base, "review")
            args = ("integrate", integration, "--base", base, "-b", "review")
            plan = json.loads(self.cli(*args, "--dry-run"))
            require(
                plan["status"] == "clean" and len(plan["changes"]) == 6, "unexpected batch preview"
            )
            require(self.head() == base, "preview published changes")
            cursor = self.cli(*args).decode().strip()
            self.meet("merged", cursor)
        else:
            cursor = self.meet("merged")
        require(self.head() == base and self.head("review") == cursor, "premature publication")
        # Each peer tests the exact staged candidate through a sparse export.
        selected = self.work / "selected"
        self.cli("checkout", cursor, selected, "--only", "agent-a", "--only", "agent-b")
        require({p.name for p in selected.iterdir()} == {"agent-a", "agent-b"}, "selection leaked")
        for role in "ab":
            link = selected / f"agent-{role}" / "latest"
            require(link.is_symlink() and link.read_bytes() == role.encode() * 4096, "bad review")
        require(self.meet("tested", cursor) == cursor, "different tested IDs")
        if self.local == "a":
            promote = ("promote", cursor, "--base", base)
            preview = json.loads(self.cli(*promote, "--dry-run"))
            require(
                preview["candidate"] == cursor and preview["verified_commits"] == 4,
                "incomplete promotion preview",
            )
            require(self.head() == base, "promotion preview moved main")
            require(self.cli(*promote).decode().strip() == cursor, "published untested commit")
            self.cli(*promote, expect=3)
        self.meet("promoted")
        require(self.head() == cursor, "wrong merged head")
        require(
            json.loads(self.cli("branches")) == ["agent-a", "agent-b", "main", "rescue", "review"],
            "missing agent branch",
        )
        page = json.loads(self.cli("changes", cursor, "--since", base, "-n", "1"))
        require(
            page["has_more"] and page["commits"][0]["parents"][0] == base,
            "first merge missing from feed",
        )
        rest = json.loads(self.cli("changes", cursor, "--since", page["cursor"]))
        require(not rest["has_more"] and rest["cursor"] == cursor, "missed final merge")
        require(
            [e["path"] for e in page["changes"] + rest["changes"]]
            == [f"agent-{role}{path}" for role in "ab" for path in ("", "/latest", "/result")],
            "incomplete agent change feed",
        )
        out = self.work / "out"
        self.cli("checkout", cursor, out)
        for role in "ab":
            link = out / f"agent-{role}" / "latest"
            require(
                link.is_symlink() and link.read_bytes() == role.encode() * 4096,
                "unexpected proposal payload",
            )
        self.cli("verify", cursor)
        if self.local == "a":
            report = json.loads(self.cli("audit", "--inventory"))
            require(len(report["heads"]) == 5, "unexpected branch count")
            backup = self.work / "backup"
            self.cli("mirror", cursor, backup)
            # A separate process must read all parents from local storage.
            result = subprocess.check_output(
                [self.binary, "--store", backup, "verify", "main", "--history"],
                timeout=60,
                env=self.env,
            )
            require(json.loads(result)["verified"] == cursor, "incorrect mirror")
        require(self.meet("integrated", cursor) == cursor, "different integration results")
        return cursor

    def run(self, workflows=False):
        base = self.head()
        self.cli("verify", base)
        identity = [base, hashlib.sha256(self.binary.read_bytes()).hexdigest()]
        require(self.meet("start", identity) == identity, "different initial heads or executables")
        old, new = b"#define ANSWER 42\n", b"#define ANSWER 43\n"
        require(self.cli("cat", base, "header.h") == old, "incorrect fixture")
        if self.local == "a":
            with self.mounted() as mnt:
                require((mnt / "header.h").read_bytes() == old, "incorrect pinned data")
                try:
                    (mnt / "forbidden").touch()
                except OSError as exc:
                    require(exc.errno == errno.EROFS, "read-only mount returned wrong error")
                else:
                    raise RuntimeError("read-only mount allowed writes")
                self.meet("pinned")
                expected = self.meet("advanced")
                require(self.head() == expected, "fresh head did not advance")
                require((mnt / "link").read_bytes() == old, "pinned mount moved")
        else:
            self.meet("pinned")
            change = self.change(new, base)
            require(change.returncode == 0, change.stderr)
            self.meet("advanced", change.stdout.decode().strip())

        common = self.head()
        require(self.cli("cat", "main", "header.h") == new, "fresh read did not advance")
        require(self.meet("race", common) == common, "different race bases")
        result = self.change(self.local.encode(), common)
        other = self.meet("results", [result.returncode, result.stdout.decode().strip()])
        require(sorted([result.returncode, other[0]]) == [0, 3], "expected one CAS winner")
        winner = self.local if result.returncode == 0 else self.remote
        won = result.stdout.decode().strip() if result.returncode == 0 else other[1]
        require(self.head() == won, "winner differs from fresh head")
        require(self.cli("cat", "main", "header.h") == winner.encode(), "bad winning bytes")
        require(self.cli("cat", base, "header.h") == old, "old bytes changed")
        self.cli("verify", base)
        self.cli("verify", won)

        if self.local == "a":
            spool = self.work / "spool"
            with self.mounted(spool) as mnt:
                with (mnt / "header.h").open("wb") as f:
                    f.write(b"rescue")
                    f.flush()
                    os.fsync(f.fileno())
                self.meet("dirty")
                self.meet("superseded")
            manifest = json.loads((spool / "pending.json").read_bytes())
            require(manifest["base"] == won, "wrong pending base")
            self.cli("fork", won, "rescue")
            subprocess.run(
                [*self.mount_cmd, "recover", spool, "rescue"], env=self.env, check=True, timeout=45
            )
        else:
            self.meet("dirty")
            change = self.change(b"concurrent", won)
            require(change.returncode == 0, change.stderr)
            self.meet("superseded")
        self.meet("recovered")
        final = {}
        for branch, value in [("main", b"concurrent"), ("rescue", b"rescue")]:
            tip = self.head(branch)
            final[branch] = tip
            require(self.cli("cat", tip, "header.h") == value, f"wrong {branch} data")
            require(
                self.cli("log", tip, "-n", "2").splitlines()[1].split()[0].decode() == won,
                f"wrong {branch} history",
            )
            self.cli("verify", tip)
        require(self.meet("finish", final) == final, "readers disagree on final heads")
        if workflows:
            final["integrated"] = self.proposals(final["main"])
        print(
            json.dumps(
                dict(
                    peer=self.local,
                    base=base,
                    binary_sha256=identity[1],
                    winner=winner,
                    race_status=result.returncode,
                    winning_commit=won,
                    **final,
                )
            )
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary")
    parser.add_argument("--role", choices=["a", "b"], required=True)
    parser.add_argument("--store", required=True)
    parser.add_argument(
        "--workflows",
        action="store_true",
        help="also race atomic agent proposals and check integration and recovery",
    )
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        Peer(args.role, args.store, args.binary, Path(tmp)).run(args.workflows)
