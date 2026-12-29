"""Synthetic launcher tests. No cloud account, Keychain, SDK or network needed."""

import contextlib
import hashlib
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts import astra_lfs_r2 as launcher, astra_r2

GIT = shutil.which("git", path="/usr/bin:/usr/local/bin:/opt/homebrew/bin")
LFS = shutil.which("git-lfs", path="/usr/bin:/usr/local/bin:/opt/homebrew/bin")
GRANT = dict(endpoint="https://" + "a"*32 + ".r2.cloudflarestorage.com",
             bucket="synthetic-bucket", prefix="projects/synthetic-test",
             accessKeyId="private-fixture-id", secretAccessKey="private-fixture-secret",
             sessionToken="private-fixture-token", initialize=False)
URI = "s3://synthetic-bucket/projects/synthetic-test"
BODY = b"synthetic LFS bytes"
OID = hashlib.sha256(BODY).hexdigest()


def line(grant=GRANT):
    return json.dumps(grant).encode() + b"\n"


# Exercise real Git LFS framing and the real private Unix socket with a stand-in
# for the separately packaged transfer adapter.
ADAPTER = r'''#!/usr/bin/env python3
import json, os, socket, struct, sys, tempfile
from pathlib import Path
here = Path(__file__).resolve().parent
env = os.environ
assert len(sys.argv) == 1 and "private-fixture" not in repr(dict(env))
assert not any(k.startswith(("AWS_", "BOTO_", "DRIFT_S3", "GIT_TRACE")) for k in env)
assert Path(env["DRIFT_BIN"]).is_absolute() and Path(env["DRIFT_BIN"]).is_file()
path, uri = env["ASTRA_R2_SOCKET"], env["ASTRA_LFS_STORE"]
assert Path(path).stat().st_mode & 0o777 == 0o600
assert Path(path).parent.stat().st_mode & 0o777 == 0o700
for name in (uri + "-other", uri):
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(5)
        s.connect(path)
        s.sendall(name.encode() + b"\n")
        if name != uri:
            assert not s.recv(1)
            continue
        assert s.recv(1) == b"+"
        s.sendall(b"get\trefs/main\t\t\t0\n")
        with s.makefile("rb") as stream:
            assert stream.read(5) == struct.pack("<BI", 0, 64)
            assert stream.read(64) == b"b"*64
for raw in sys.stdin:
    msg = json.loads(raw)
    op = msg["event"]
    if op == "terminate":
        break
    if op == "init":
        print("{}", flush=True)
        continue
    with (here/"seen").open("a") as record:
        print(json.dumps([op, uri, path, env["DRIFT_BIN"]]), file=record)
    if (here/"fail").exists():
        print("private-fixture-adapter", file=sys.stderr)
        sys.exit(1)
    reply = dict(event="complete", oid=msg["oid"])
    if op == "download":
        with tempfile.NamedTemporaryFile(delete=False) as f:
            f.write(b"synthetic LFS bytes")
            reply["path"] = f.name
    else:
        assert op == "upload" and Path(msg["path"]).read_bytes() == b"synthetic LFS bytes"
    print(json.dumps(reply), flush=True)
'''


class GrantLauncher(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name).resolve()
        self.repo = self.work / "trusted repo"
        self.repo.mkdir()
        (self.repo / ".git").mkdir()
        tools = self.work / "Astra tools with spaces"
        tools.mkdir()
        (self.work / "scripts").symlink_to(tools, target_is_directory=True)
        self.adapter = tools / "astra-lfs"
        self.adapter.write_text(ADAPTER)
        self.adapter.chmod(0o700)
        self.binary = tools / "trusted drift"
        self.binary.write_text("#!/bin/sh\nexit 0\n")
        self.binary.chmod(0o700)
        self.socket_paths = []
        self.client = Mock()
        self.client.get_object.side_effect = self.get
        self.sdk = Mock()
        self.sdk.session.Session.return_value.client.return_value = self.client
        self.modules = {"boto3": self.sdk, "botocore.config": SimpleNamespace(Config=SimpleNamespace)}
        self.args = ["--repo", str(self.repo), "--bin", str(self.binary),
                     "--git", GIT or "/bin/sh", "--git-lfs", LFS or "/bin/sh", "--"]

    def get(self, **kwargs):
        self.socket_paths.append(Path(os.environ["ASTRA_R2_SOCKET"]))
        self.assertEqual(kwargs, dict(Bucket=GRANT["bucket"], Key=GRANT["prefix"] + "/refs/main"))
        return dict(ContentLength=64, Body=io.BytesIO(b"b"*64), ETag='"synthetic"')

    def invoke(self, *action, grant=None, status=0):
        source = io.TextIOWrapper(io.BytesIO(line() if grant is None else grant))
        old_mask = os.umask(0o077)
        try:
            with (patch.dict(sys.modules, self.modules), patch.object(sys, "stdin", source),
                  patch.object(launcher, "ROOT", self.work),
                  patch.dict(os.environ, dict(AWS_SECRET_ACCESS_KEY="private-fixture-ambient",
                                             GIT_TRACE="1", GIT_DIR="/nonexistent",
                                             DRIFT_S3_BRIDGE="private-fixture-bridge"), clear=True),
                  contextlib.redirect_stderr(io.StringIO()) as err,
                  contextlib.redirect_stdout(io.StringIO()) as out):
                result = launcher.main([*self.args, *action])
        finally:
            source.close()
            os.umask(old_mask)
        self.assertNotIn("private-fixture", err.getvalue()+out.getvalue())
        self.assertNotIn(GRANT["endpoint"], err.getvalue()+out.getvalue())
        if status is None:
            self.assertNotEqual(result, 0)
        else:
            self.assertEqual(result, status, err.getvalue())
        for path in self.socket_paths:
            self.assertFalse(path.parent.exists())

    def test_invalid_actions_and_grants(self):
        for cmd in ([], ["install"], ["env"], ["push"], ["pull", "origin", "HEAD"],
                    ["fetch", "--all"], ["push", "origin", "--stdin"],
                    ["push", "origin", "HEAD:other"], ["fetch", "https://untrusted/"]):
            with self.subTest(cmd=cmd), self.assertRaises(ValueError):
                launcher.operation(cmd)
        for field, value in (("initialize", True), ("sessionToken", ""), ("prefix", ""),
                             ("prefix", "a/../b"), ("endpoint", "https://example.invalid")):
            self.invoke("pull", grant=line(dict(GRANT, **{field: value})), status=1)
        for raw in (line()+line(), line().rstrip(), b"x"*16385+b"\n"):
            self.invoke("fetch", grant=raw, status=1)
        self.sdk.session.Session.assert_not_called()

    def test_filters_are_bounded_single_arguments_on_downloads_only(self):
        patterns = "Scene files/*.bin,Other/**/Take ??.bin"
        for command in (
            ["pull", "--include=" + patterns, "--exclude=Scene files/Temp/**", "origin"],
            ["fetch", "--exclude=tmp/**", "--include=" + patterns, "origin", "HEAD"],
            ["fetch", "--include=" + "a"*256],
            ["pull", "--exclude=" + ",".join(["x"]*16)],
            ["pull", "--include=" + ("a"*127 + ",")*15 + "a"*128],
            ["fetch", "origin", "main"], ["pull"], ["push", "origin", "HEAD"],
        ):
            with self.subTest(command=command):
                self.assertEqual(launcher.operation(["--", *command]), command)

        for value in ("", " ", " a", "a ", "a, b", "a,", ",a", "a,,b", "/a", "a/",
                      "a//b", ".", "a/./b", "a/../b", ".GIT/config", "--all", "!a", "a[bc]",
                      "a\\b", "a\x00b", "a\nb", "a\tb", "a;b", "$(command)", "a=1", "a***",
                      "a"*257, ",".join(["a"]*17), ("a"*127 + ",")*15 + "a"*129):
            for flag in ("--include=", "--exclude="):
                with self.subTest(flag=flag, value=value), self.assertRaises(ValueError):
                    launcher.operation(["fetch", flag + value, "origin"])

        for command in (["push", "--include=a", "origin"], ["push", "origin", "--exclude=b"],
                        ["pull", "--include", "a"], ["pull", "-Ia"], ["fetch", "-Xb"],
                        ["pull", "--include=a", "--include=b"], ["fetch", "--exclude=a", "--exclude=b"],
                        ["fetch", "--include=a", "--all"], ["pull", "origin", "--include=a"],
                        ["fetch", "--include=a", "origin", "--stdin"], ["pull", "--include=a", "origin", "HEAD"]):
            with self.subTest(command=command), self.assertRaises(ValueError):
                launcher.operation(command)

        for action in (["push", "--exclude=a", "origin"], ["pull", "--include="],
                       ["fetch", "--include=a", "--all"]):
            with self.subTest(action=action), self.assertRaises(SystemExit) as rejected:
                self.invoke(*action)
            self.assertEqual(rejected.exception.code, 2)
        self.sdk.session.Session.assert_not_called()

    def test_sdk_failure_is_private_and_closes(self):
        def failed(**kwargs):
            self.get(**kwargs)
            print(GRANT["secretAccessKey"], file=sys.stderr)
            raise RuntimeError(GRANT["sessionToken"])

        self.client.get_object.side_effect = failed
        self.invoke("pull", status=1)
        self.client.close.assert_called_once()
        self.assertTrue(self.socket_paths)
        self.sdk.session.Session.assert_called_once_with(
            aws_access_key_id=GRANT["accessKeyId"], aws_secret_access_key=GRANT["secretAccessKey"],
            aws_session_token=GRANT["sessionToken"], region_name="auto")
        options = self.sdk.session.Session.return_value.client.call_args.kwargs
        self.assertEqual(options["endpoint_url"], GRANT["endpoint"])
        self.assertEqual(options["config"].retries, {"total_max_attempts": 1})
        self.assertEqual(options["config"].proxies, {})
        event, check = self.client.meta.events.register.call_args.args
        self.assertEqual(event, "before-send.s3")
        check(SimpleNamespace(url=GRANT["endpoint"]+"/object"))
        with self.assertRaises(ValueError):
            check(SimpleNamespace(url=GRANT["endpoint"]+".invalid/object"))

    def test_requires_repository_and_initialized_main(self):
        self.repo.chmod(0o777)
        self.invoke("pull", status=1)
        self.repo.chmod(0o700)
        (self.repo / ".git").rmdir()
        self.invoke("pull", status=1)
        self.sdk.session.Session.assert_not_called()
        (self.repo / ".git").mkdir()
        self.client.get_object.side_effect = [
            FileNotFoundError("private-fixture-error"),
            dict(ContentLength=64, Body=io.BytesIO(b"X"*64), ETag='"synthetic"'),
        ]
        with patch.object(launcher, "transfer") as transfer:
            self.invoke("fetch", status=1)
            self.invoke("push", "origin", status=1)
            transfer.assert_not_called()
        self.assertEqual(self.client.close.call_count, 2)

    def test_interrupted_transfer_stops_process_group_and_removes_socket(self):
        with (patch("subprocess.run") as check, patch("subprocess.Popen") as spawn,
              patch("os.killpg") as stop):
            check.return_value = SimpleNamespace(returncode=0, stdout=os.fsencode(self.repo)+b"\n")
            child = spawn.return_value.__enter__.return_value
            child.pid = 123
            child.wait.side_effect = KeyboardInterrupt
            self.invoke("fetch", "origin", "HEAD", status=130)
            stop.assert_called_once_with(123, signal.SIGKILL)
            self.assertTrue(spawn.call_args.kwargs["start_new_session"])
            self.assertEqual(spawn.call_args.kwargs["stdin"], subprocess.DEVNULL)
            self.assertNotIn("private-fixture", repr(spawn.call_args))
            self.assertNotIn("ASTRA_R2_SOCKET", check.call_args.kwargs["env"])
            self.assertEqual(spawn.call_args.args[0][-4:], ["lfs", "fetch", "origin", "HEAD"])
        self.client.close.assert_called_once()

    def test_direct_blood_runner_still_scopes_the_socket(self):
        with (patch.dict(sys.modules, self.modules), patch("subprocess.run") as run):
            run.return_value.returncode = 7
            self.assertEqual(astra_r2.run(self.binary, ["head", "main"], GRANT), 7)
            run.assert_called_once_with([str(self.binary), "--store", URI, "head", "main"],
                                        stdin=subprocess.DEVNULL, check=False)
            with self.assertRaises(ValueError):
                astra_r2.run(self.binary, ["head", "main", "--store=other"], GRANT)
        self.client.close.assert_called_once()

    @unittest.skipUnless(GIT and LFS, "install trusted git and git-lfs")
    def test_real_git_lfs_private_adapter(self):
        def git(*args):
            subprocess.run([GIT, *args], cwd=self.repo, capture_output=True, check=True, timeout=20,
                           env=dict(PATH=os.defpath, HOME=str(self.work), TMPDIR=str(self.work),
                                    GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull))

        git("init", "-q", "--template=", "-b", "main")
        git("remote", "add", "origin", str(self.work / "unused-local-origin"))
        git("config", "lfs.customtransfer.astra.args", "unwanted")
        git("config", "lfs.customtransfer.astra.path", "/nonexistent")
        git("config", "lfs.transfer.maxretries", "1")
        asset = self.repo / "sample.blob"
        pointer = f"version https://git-lfs.github.com/spec/v1\noid sha256:{OID}\nsize {len(BODY)}\n"
        asset.write_text(pointer)
        (self.repo / ".gitattributes").write_text("*.blob filter=lfs diff=lfs merge=lfs -text\n")
        git("add", ".gitattributes", asset.name)
        git("-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "fixture")
        self.invoke("fetch", "origin", "HEAD")
        obj = self.repo / ".git/lfs/objects" / OID[:2] / OID[2:4] / OID
        self.assertEqual(asset.read_text(), pointer)
        self.assertEqual(obj.read_bytes(), BODY)
        obj.unlink()
        self.invoke("pull", "origin")
        self.assertEqual(asset.read_bytes(), BODY)
        self.invoke("push", "origin", "HEAD")
        events = [json.loads(x) for x in (self.adapter.parent/"seen").read_text().splitlines()]
        self.assertEqual([e[0] for e in events], ["download", "download", "upload"])
        for _, uri, path, binary in events:
            self.assertEqual((uri, binary), (URI, str(self.binary)))
            self.assertFalse(Path(path).parent.exists())
        config = (self.repo/".git/config").read_text()
        self.assertIn("unwanted", config)
        self.assertNotIn("standalonetransferagent", config)
        self.assertNotIn("private-fixture", config)
        self.assertEqual(self.client.close.call_count, 3)
        (self.adapter.parent / "fail").touch()
        self.invoke("push", "origin", "HEAD", status=None)
        self.assertEqual(self.client.close.call_count, 4)


if __name__ == "__main__":
    unittest.main()
