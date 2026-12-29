"""DRIFT_TEST_MOTO=1 DRIFT_BIN=/path/to/drift python3 -IB tests/test_lfs_session.py"""

import contextlib
import io
import json
import logging
import os
from pathlib import Path
import random
import re
import secrets
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
from reference.driftfs.layout import key
from reference.driftfs.repo import Repo
from reference.driftfs.store import S3Store
from scripts import astra_lfs_r2 as launcher
from test_lfs_adapter import ALT, GIT, LFS, SHOT, object_path, pointer

BUCKET = "astra-lfs-session"
PREFIX = "jobs/synthetic"
ENDPOINT = "https://" + "a" * 32 + ".r2.cloudflarestorage.com"


@unittest.skipUnless(os.getenv("DRIFT_TEST_MOTO") == "1" and os.getenv("DRIFT_BIN")
                     and GIT and LFS, "requires DRIFT_TEST_MOTO=1, DRIFT_BIN, git and git-lfs")
class GrantSession(unittest.TestCase):
    def setUp(self):
        self.binary = Path(os.environ["DRIFT_BIN"]).resolve(strict=True)
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        tools = self.root / "tools"
        tools.mkdir()
        (tools / "git-lfs").symlink_to(LFS)
        self.env = dict(PATH=f"{tools}:/usr/bin:/bin", HOME=str(self.root), TMPDIR=str(self.root),
                        GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                        GIT_ATTR_NOSYSTEM="1", GIT_ALLOW_PROTOCOL="file", GIT_TERMINAL_PROMPT="0",
                        GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="core.hooksPath",
                        GIT_CONFIG_VALUE_0=os.devnull, GIT_CEILING_DIRECTORIES=str(self.root.parent),
                        AWS_CONFIG_FILE=os.devnull, AWS_SHARED_CREDENTIALS_FILE=os.devnull,
                        BOTO_CONFIG=os.devnull, AWS_EC2_METADATA_DISABLED="true")
        stack.enter_context(patch.dict(os.environ, self.env, clear=True))
        stack.callback(logging.disable, logging.root.manager.disable)
        logging.disable(logging.CRITICAL)
        import boto3
        from botocore.config import Config
        from botocore.httpsession import URLLib3Session
        from moto import mock_aws

        # The SDK signs and runs the launcher's endpoint guard before this seam.
        # No fallback to a real HTTP connection is possible, even during setup.
        self.calls = []
        stack.enter_context(patch.object(URLLib3Session, "send", self.send))
        stack.enter_context(mock_aws())
        client = stack.enter_context(contextlib.closing(boto3.session.Session().client(
            "s3", region_name="us-east-1", config=Config(retries={"total_max_attempts": 1}))))
        client.create_bucket(Bucket=BUCKET)
        self.store = S3Store(BUCKET, PREFIX, client=client)

    def send(self, request):
        from moto.core.models import botocore_stubber

        path = f"{ENDPOINT}/{BUCKET}/{PREFIX}/"
        self.assertTrue(request.url.startswith(path))
        name = request.url[len(path):]
        self.assertTrue(re.fullmatch(r"refs/main|(?:packs|pages|commits)/[a-f0-9]{2}/[a-f0-9]{64}", name))
        self.assertTrue(request.headers.get("X-Amz-Security-Token") == self.token)
        self.assertTrue(request.headers.get("Authorization", b"").startswith(b"AWS4-HMAC-SHA256 "))
        self.assertIn(request.method, ("GET", "PUT"))
        self.calls.append((request.method, name))
        if request.method == "PUT":
            self.assertTrue(self.writable)
            if name == "refs/main":
                self.assertTrue(request.headers.get("If-Match"))
            else:
                self.assertTrue(request.headers.get("If-None-Match") == b"*")
        request.url = request.url.replace(ENDPOINT, "https://s3.amazonaws.com", 1)
        return botocore_stubber("before-send.s3", request)

    def git(self, cwd, *args, skip=False):
        env = self.env | ({"GIT_LFS_SKIP_SMUDGE": "1"} if skip else {})
        result = subprocess.run([GIT, *args], cwd=cwd, env=env, capture_output=True,
                                stdin=subprocess.DEVNULL, timeout=30)
        self.assertEqual(result.returncode, 0, args)
        return result.stdout

    def invoke(self, repo, *action):
        self.calls.clear()
        self.writable = action[0] == "push"
        grant = dict(bucket=BUCKET, prefix=PREFIX, endpoint=ENDPOINT, initialize=False,
                     accessKeyId=secrets.token_hex(12), secretAccessKey=secrets.token_hex(20),
                     sessionToken=secrets.token_hex(24))
        self.token = grant["sessionToken"].encode()
        config = repo / ".git/config"
        before = config.read_bytes()
        args = ["--repo", str(repo), "--bin", str(self.binary),
                "--git", GIT, "--git-lfs", LFS, "--", *action]
        read, write = os.pipe()
        with os.fdopen(write, "wb") as pipe:
            pipe.write(json.dumps(grant).encode() + b"\n")
        mask = os.umask(0o077)
        try:
            with (os.fdopen(read) as stream, patch.object(sys, "stdin", stream),
                  patch.dict(os.environ, self.env, clear=True),
                  patch.object(subprocess, "Popen", wraps=subprocess.Popen) as children,
                  contextlib.redirect_stdout(io.StringIO()) as out,
                  contextlib.redirect_stderr(io.StringIO()) as err):
                status = launcher.main(args)
        finally:
            os.umask(mask)
        self.assertEqual(status, 0, action)
        self.assertTrue(out.getvalue() == err.getvalue() == "")
        # Check real child arguments and environments without echoing any grant data.
        values = [grant[k] for k in ("accessKeyId", "secretAccessKey", "sessionToken")]
        self.assertTrue(children.called)
        for child in children.call_args_list:
            self.assertEqual(child.kwargs["stdin"], subprocess.DEVNULL)
            self.assertFalse(any(value in repr(child) for value in values))
        for path in repo.rglob("*"):
            if path.is_file():
                data = path.read_bytes()
                self.assertFalse(any(value.encode() in data for value in values))
        self.assertTrue(config.read_bytes() == before)
        self.assertIn(("GET", "refs/main"), self.calls)

    def test_existing_main_upload_and_selected_pull(self):
        seed = self.root / "unrelated"
        seed.mkdir()
        (seed / "notes.txt").write_bytes(b"Keep this document.\n")
        old = Repo(self.store, workers=1).push("main", seed)
        writer = self.root / "Editor A"
        self.git(self.root, "init", "-q", "--template=", "-b", "main", writer)
        self.git(writer, "remote", "add", "origin", str(self.root / "local-only"))
        self.git(writer, "lfs", "install", "--local", "--skip-repo")
        (writer / ".gitattributes").write_text("*.bin filter=lfs diff=lfs merge=lfs -text\n")
        rng = random.Random(8348)
        files = {SHOT: rng.randbytes((1 << 20) + 17), ALT: rng.randbytes(256013)}
        for name, data in files.items():
            (writer / name).parent.mkdir()
            (writer / name).write_bytes(data)
        self.git(writer, "add", ".gitattributes", SHOT, ALT)
        self.git(writer, "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid",
                 "commit", "-qm", "Add two takes")
        for name, data in files.items():
            self.assertEqual(self.git(writer, "show", f"HEAD:{name}"), pointer(data))
        self.invoke(writer, "push", "origin", "HEAD")
        self.assertEqual(self.calls.count(("PUT", "refs/main")), len(files))
        tip = Repo(self.store, workers=1).snapshot()
        tip.verify()
        self.assertNotEqual(tip.id, old.id)
        self.assertEqual(tip.read("notes.txt"), b"Keep this document.\n")
        packs = {}
        for name, data in files.items():
            logical = "lfs/" + object_path(data).as_posix()
            self.assertTrue(tip.read(logical) == data)
            packs[name] = {key("packs", loc[2]) for loc in tip.entry(logical)["chunks"]}
        self.assertTrue(packs[SHOT] and packs[ALT] and packs[SHOT].isdisjoint(packs[ALT]))

        def clone(name):
            peer = self.root / name
            self.git(self.root, "clone", "--template=", "--no-local",
                     "-c", "filter.lfs.process=git-lfs filter-process",
                     "-c", "filter.lfs.required=true", writer, peer, skip=True)
            for path, data in files.items():
                self.assertEqual((peer / path).read_bytes(), pointer(data))
                self.assertFalse((peer / ".git/lfs/objects" / object_path(data)).exists())
            return peer

        def check(peer, *, received=(), cached=(), materialized=()):
            self.assertTrue(all(method == "GET" for method, _ in self.calls))
            self.assertEqual({path for _, path in self.calls if path.startswith("packs/")},
                             set().union(*(packs[path] for path in received)))
            for path, data in files.items():
                obj = peer / ".git/lfs/objects" / object_path(data)
                self.assertEqual(obj.exists(), path in cached, path)
                if path in cached:
                    self.assertTrue(obj.read_bytes() == data, path)
                expected = data if path in materialized else pointer(data)
                self.assertTrue((peer / path).read_bytes() == expected, path)

        # With no flags the existing repository configuration still applies.
        peer = clone("Editor B")
        self.git(peer, "config", "--local", "lfs.fetchinclude", SHOT)
        self.invoke(peer, "pull", "origin")
        check(peer, received=[SHOT], cached=[SHOT], materialized=[SHOT])

        peer = clone("Filtered editor")
        self.git(peer, "config", "--local", "lfs.fetchinclude", ALT)
        self.git(peer, "config", "--local", "lfs.fetchexclude", SHOT)
        # Replacing just one side must not silently clear the other side.
        self.invoke(peer, "fetch", "--include=Scene files/*.bin", "origin", "HEAD")
        check(peer)
        self.invoke(peer, "pull", "--exclude=Alternate cuts/*.bin", "origin")
        check(peer)

        # Both flags override the opposite saved policy, without editing it.
        self.invoke(peer, "fetch", f"--include={SHOT},{ALT}", "--exclude=Alternate cuts/*",
                    "origin", "HEAD")
        check(peer, received=[SHOT], cached=[SHOT])
        self.git(peer, "config", "--local", "lfs.fetchinclude", SHOT)
        self.git(peer, "config", "--local", "lfs.fetchexclude", ALT)
        self.invoke(peer, "pull", f"--exclude={SHOT}", "--include=Alternate cuts/*.bin", "origin")
        # The excluded take stays a pointer even though its bytes are local.
        check(peer, received=[ALT], cached=[SHOT, ALT], materialized=[ALT])
        self.assertEqual(Repo(self.store).head("main")[0], tip.id)


if __name__ == "__main__":
    unittest.main()
