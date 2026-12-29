"""Exercise the real loopback gateway with --reference or DRIFT_BIN."""

from __future__ import annotations

import base64
import concurrent.futures
import contextlib
import hashlib
import http.client
import io
import json
import os
import random
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bridges.cloud.staging import BLOCK, Staging
from reference.driftfs.layout import FRAME, Packer
from reference.driftfs.store import Missing
from scripts import astra_auth, astra_gateway


def sha(data):
    return hashlib.sha256(data).hexdigest()


class GatewayTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = self.root / "objects"
        self.auth = self.root / "auth.json"
        self.tokens = self.root / "tokens"
        self.credentials("init", "--output-dir", str(self.tokens))
        engine = (
            ["--bin", os.environ["DRIFT_BIN"]] if os.environ.get("DRIFT_BIN") else ["--reference"]
        )
        self.opts = astra_gateway.options(
            engine
            + [
                "--store",
                str(self.store),
                "--auth-file",
                str(self.auth),
                "--state",
                str(self.root / "state"),
                "--port",
                "0",
                "--init",
            ]
        )
        self.stack = self.enter_service()
        self.addCleanup(lambda: self.stack.close())
        self.base = self.json("GET", "/v1/head")["commit"]

    def credentials(self, *args):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(0, astra_auth.main([*args, "--auth-file", str(self.auth)]))

    def enter_service(self):
        stack = contextlib.ExitStack()
        self.server = stack.enter_context(astra_gateway.serve(self.opts))
        thread = threading.Thread(target=self.server.serve_forever, args=(0.02,))
        thread.start()
        stack.callback(thread.join, 5)
        stack.callback(self.server.shutdown)
        return stack

    def restart(self):
        self.stack.close()
        self.stack = self.enter_service()

    def request(self, method, route, body=None, *, actor="agent", headers=None, status=200):
        header = dict(headers or {})
        if actor:
            header["Authorization"] = (
                "Bearer " + (self.tokens / f"{actor}.token").read_text().strip()
            )
        if isinstance(body, dict):
            header["Content-Type"] = "application/json"
            body = json.dumps(body).encode()
        with contextlib.closing(
            http.client.HTTPConnection(*self.server.server_address, timeout=30)
        ) as client:
            client.request(method, route, body=body, headers=header)
            reply = client.getresponse()
            data = reply.read()
            if status is not None:
                self.assertEqual(reply.status, status, (method, route, data[:128]))
            if method == "HEAD":
                self.assertEqual(data, b"")
            return reply, data

    def json(self, *args, **kw):
        return json.loads(self.request(*args, **kw)[1])

    def spec(self, path, data, **fields):
        return {
            "branch": "main",
            "path": path,
            "base": self.base,
            "size": len(data),
            "message": "Publish",
            "sha256": sha(data),
            **fields,
        }

    def begin(self, spec, **kw):
        return self.json("POST", "/v1/uploads", spec, **kw)

    def put(self, key, offset, data, *, checksum=None, **kw):
        return self.json(
            "PUT",
            f"/v1/uploads/{key}?offset={offset}",
            data,
            headers={"X-Astra-SHA256": checksum or sha(data)},
            **kw,
        )

    def finish(self, key, **kw):
        return self.json("POST", f"/v1/uploads/{key}/commit", {}, **kw)

    def stage(self, spec, data, **kw):
        key = self.begin(spec, **kw)["id"]
        for start in range(0, len(data), BLOCK):
            self.put(key, start, data[start : start + BLOCK], **kw)
        return key

    def publish(self, spec, data, **kw):
        return self.finish(self.stage(spec, data, **kw), **kw)["commit"]

    def batch(self, base, *ops, branch="main"):
        return {"branch": branch, "base": base, "message": "Organize 🎬", "ops": list(ops)}

    def test_apply_ordered_batch_preserves_file_pins(self):
        data = b"asset"
        base = self.publish(self.spec("inbox/asset", data), data)
        before = self.json("GET", "/v1/tree")
        packs = set((self.store / "packs").glob("*/*"))
        path = "作品/reel/take + #1"
        batch = self.batch(
            base,
            {"op": "mkdir", "path": "作品"},
            {"op": "rename", "path": "inbox", "to": "作品/reel"},
            {"op": "rename", "path": "作品/reel/asset", "to": path},
            {"op": "chmod", "path": path, "mode": 0o600},
            {"op": "chmod", "path": "作品/reel", "mode": 0o750},
            {"op": "mkdir", "path": "cache", "mode": 0},
        )
        reply = self.json("POST", "/v1/apply", batch)
        self.assertEqual({"commit"}, reply.keys())
        pin = reply["commit"]
        self.assertRegex(pin, "^[a-f0-9]{64}$")
        self.assertEqual(self.json("GET", "/v1/head"), reply)
        tip = self.json("GET", "/v1/log?limit=1")["commits"][0]
        self.assertEqual((tip["parents"], tip["message"]), ([base], batch["message"]))
        self.request("POST", "/v1/apply", batch, status=409)
        rows = {e["path"]: e for e in self.json("GET", "/v1/tree")["entries"]}
        self.assertEqual(
            {k: e["mode"] for k, e in rows.items()},
            {"作品": 0o755, "作品/reel": 0o750, path: 0o600, "cache": 0},
        )
        self.assertEqual(rows[path]["content_id"], before["entries"][-1]["content_id"])
        self.assertEqual(packs, set((self.store / "packs").glob("*/*")))
        remove = self.batch(
            pin, *({"op": "delete", "path": p} for p in (path, "作品/reel", "作品", "cache"))
        )
        self.request("POST", "/v1/apply", remove)
        self.restart()
        self.assertEqual([], self.json("GET", "/v1/tree")["entries"])
        self.assertEqual(before, self.json("GET", "/v1/tree?ref=" + base))
        for ref, name in ((base, "inbox/asset"), (pin, path)):
            url = "/v1/file?" + urlencode({"ref": ref, "path": name})
            self.assertEqual(self.request("GET", url)[1], data)

    def test_apply_grants_cover_every_path(self):
        self.credentials(
            "add",
            "--name",
            "sync",
            "--branch",
            "main",
            "--subtree",
            "work",
            "--output-dir",
            str(self.tokens),
        )
        mkdir = {"op": "mkdir", "path": "work"}
        batch = self.batch(self.base, mkdir)
        self.request("POST", "/v1/apply", batch, actor=None, status=401)
        self.request("POST", "/v1/apply", batch, actor="viewer", status=403)
        self.request("POST", "/v1/apply", batch | {"branch": "other"}, actor="sync", status=403)
        for op in (
            {"op": "rename", "path": "work", "to": "workshop"},
            {"op": "rename", "path": "workshop", "to": "work/a"},
            {"op": "delete", "path": "outside"},
            {"op": "chmod", "path": "workshop", "mode": 0},
        ):
            self.request(
                "POST", "/v1/apply", self.batch(self.base, mkdir, op), actor="sync", status=403
            )
        self.assertEqual(self.base, self.json("GET", "/v1/head")["commit"])
        reply = self.json("POST", "/v1/apply", batch, actor="sync")
        self.assertEqual(reply, self.json("GET", "/v1/head"))

    def test_apply_conflicts_are_atomic_and_never_resolve_links(self):
        source = self.root / "fixture"
        (source / "dir").mkdir(parents=True)
        (source / "dir/file").write_bytes(b"test")
        (source / "link").symlink_to("dir")
        pin = self.server.origin.repo.push("main", source, self.base).id
        before = self.json("GET", "/v1/tree")
        for op in (
            {"op": "mkdir", "path": "dir"},
            {"op": "mkdir", "path": "missing/new"},
            {"op": "mkdir", "path": "dir/file/sub"},
            {"op": "mkdir", "path": "link/new"},
            {"op": "delete", "path": "link/file"},
            {"op": "delete", "path": "dir"},
            {"op": "delete", "path": "missing"},
            {"op": "chmod", "path": "link", "mode": 0o777},
            {"op": "rename", "path": "dir", "to": "dir/sub"},
            {"op": "rename", "path": "dir/file", "to": "dir"},
            {"op": "rename", "path": "dir/file", "to": "link/new"},
        ):
            with self.subTest(op=op):
                batch = self.batch(
                    pin,
                    {"op": "chmod", "path": "dir", "mode": 0},
                    {"op": "mkdir", "path": "temp"},
                    op,
                )
                self.request("POST", "/v1/apply", batch, status=409)
                self.assertEqual(before, self.json("GET", "/v1/tree"))

    def test_apply_package_links_move_and_remove_only_the_link(self):
        self.credentials("add", "--name", "sync", "--branch", "main", "--subtree", "pkg",
                         "--output-dir", str(self.tokens))
        mkdir = lambda name: {"op": "mkdir", "path": name}
        alias = {"op": "symlink", "path": "pkg/.bin/tool", "target": "../src/cli.js"}
        base = self.json("POST", "/v1/apply", self.batch(
            self.base, mkdir("pkg"), mkdir("pkg/src"), mkdir("pkg/.bin"), alias
        ), actor="sync")["commit"]
        old = self.json("GET", "/v1/tree")
        self.assertEqual(next(e for e in old["entries"] if e["kind"] == "link")["target"], alias["target"])
        for op, actor, status in (
            ({"op": "rename", "path": "pkg/.bin/tool", "to": "escape"}, "agent", 409),
            ({"op": "rename", "path": "pkg/.bin/tool", "to": "pkg/escape"}, "sync", 403),
            ({"op": "symlink", "path": "pkg/escape", "target": "../outside"}, "sync", 403),
            ({"op": "symlink", "path": "pkg", "target": "other"}, "sync", 409),
            (alias, "agent", 409),
        ):
            self.request("POST", "/v1/apply", self.batch(base, op), actor=actor, status=status)
            self.assertEqual(self.json("GET", "/v1/tree"), old)
        moved = self.json("POST", "/v1/apply", self.batch(base,
            {"op": "rename", "path": "pkg/.bin/tool", "to": "pkg/.bin/app"}
        ), actor="sync")["commit"]
        self.json("POST", "/v1/apply", self.batch(moved,
            {"op": "delete", "path": "pkg/.bin/app"}
        ), actor="sync")
        self.assertEqual({e["path"] for e in self.json("GET", "/v1/tree")["entries"]},
                         {"pkg", "pkg/src", "pkg/.bin"})
        self.assertEqual(self.json("GET", "/v1/tree?ref=" + base), old)

    def test_apply_links_rechecked_on_directory_move(self):
        self.credentials("add", "--name", "scope", "--branch", "main", "--subtree", "pkg",
                         "--output-dir", str(self.tokens))
        self.request("POST", "/v1/apply", self.batch(self.base,
            {"op": "symlink", "path": "pkg", "target": "outside"}
        ), actor="scope", status=403)
        base = self.json("POST", "/v1/apply", self.batch(self.base,
            {"op": "mkdir", "path": "pkg"}, {"op": "mkdir", "path": "pkg/a"},
            {"op": "mkdir", "path": "pkg/a/b"},
            {"op": "symlink", "path": "pkg/a/b/alias", "target": "../../other"},
        ), actor="scope")["commit"]
        for name, actor, status in [("pkg/b", "scope", 403), ("b", "agent", 409)]:
            move = {"op": "rename", "path": "pkg/a/b", "to": name}
            self.request("POST", "/v1/apply", self.batch(base, move), actor=actor, status=status)
            self.assertEqual(self.json("GET", "/v1/head")["commit"], base)

    def test_apply_rejects_malformed_and_local_source_fields(self):
        mkdir = {"op": "mkdir", "path": "safe"}
        batch = self.batch(self.base, mkdir)
        for fields in (
            {"base": "main"},
            {"base": None},
            {"branch": "../main"},
            {"unknown": 1},
            {"message": "a\0b"},
            {"message": "é" * 2049},
            {"message": "publish\n\nAstra-Upload: " + "a" * 32},
            {"ops": []},
            {"ops": None},
            {"ops": [mkdir] * 257},
        ):
            self.request("POST", "/v1/apply", batch | fields, status=400)
        for op in (
            None,
            [],
            {},
            {"op": []},
            {"op": "delete"},
            {"op": "chmod", "path": "a"},
            {"op": "put", "path": "a", "source": "data"},
            {"op": "symlink", "path": "a", "target": "../escape"},
            {"op": "symlink", "path": "a", "target": "/etc/hosts"},
            {"op": "symlink", "path": "a", "target": "name/../exit"},
            {"op": "symlink", "path": "a", "target": "a" * 4096},
            {"op": "symlink", "path": "a", "target": []},
            {"op": "symlink", "path": "a"},
            {"op": "rename", "path": "a", "to": "../b"},
            {"op": "delete", "path": "a", "mode": 0},
            mkdir | {"source": "data"},
            mkdir | {"mode": True},
            mkdir | {"mode": -1},
            mkdir | {"mode": 0o1000},
            mkdir | {"mode": 1.5},
            *(mkdir | {"path": p} for p in (None, "", "/", ".", "a/../b", "a//b", "é" * 128)),
        ):
            with self.subTest(op=op):
                self.request("POST", "/v1/apply", self.batch(self.base, op), status=400)
        duplicate = json.dumps(batch).replace('"safe"', '"x","path":"safe"').encode()
        self.request(
            "POST", "/v1/apply", duplicate, headers={"Content-Type": "application/json"}, status=400
        )
        self.request("POST", "/v1/apply", batch | {"message": "a" * 65536}, status=413)
        self.assertEqual(self.base, self.json("GET", "/v1/head")["commit"])

    def test_apply_competes_with_upload_and_shares_publication_limit(self):
        batch = self.batch(self.base, {"op": "mkdir", "path": "folder"})
        key = self.stage(self.spec("clip", b"bytes"), b"bytes")
        origin = self.server.origin
        with origin._publication(), origin._publication():
            busy, _ = self.request("POST", "/v1/apply", batch, status=503)
            self.assertTrue(busy.getheader("Retry-After"))
        with patch.object(origin.repo, "head", side_effect=OSError("private diagnostics")):
            _, error = self.request("POST", "/v1/apply", batch, status=502)
            self.assertNotIn(b"private", error)
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            edit = pool.submit(self.request, "POST", "/v1/apply", batch, status=None)
            upload = pool.submit(self.request, "POST", f"/v1/uploads/{key}/commit", {}, status=None)
            results = [result.result()[0].status for result in (edit, upload)]
        self.assertEqual([200, 409], sorted(results))
        rows = self.json("GET", "/v1/tree")["entries"]
        self.assertEqual([e["path"] for e in rows], ["folder" if results[0] == 200 else "clip"])

    def test_apply_bounds_include_moved_descendants(self):
        self.json("POST", "/v1/fork", {"base": self.base, "branch": "topic"})
        long = ["/".join(["x" * 255] * n) for n in range(1, 17)]
        self.assertEqual(len(long[-1]), 4095)
        # The destination fits by itself, but the child would exceed PATH_MAX.
        batch = self.batch(
            self.base,
            *({"op": "mkdir", "path": p} for p in ["src", "src/sub", *long[:-1]]),
            {"op": "rename", "path": "src", "to": long[-1]},
            branch="topic",
        )
        self.request("POST", "/v1/apply", batch, status=400)
        self.assertEqual(self.base, self.json("GET", "/v1/head?ref=topic")["commit"])
        batch["ops"] = [{"op": "mkdir", "path": str(n)} for n in range(256)]
        pin = self.json("POST", "/v1/apply", batch)["commit"]
        topic = self.json("GET", "/v1/tree?ref=topic")
        self.assertEqual((pin, 256), (topic["commit"], len(topic["entries"])))
        self.assertEqual(self.base, self.json("GET", "/v1/head")["commit"])

    def patch_body(self, base, size, keep, *parts, path="file"):
        return {
            "branch": "main",
            "base": base,
            "path": path,
            "message": "Save changes",
            "size": size,
            "keep": keep,
            "parts": [
                {"offset": n, "data": base64.b64encode(data).decode("ascii")} for n, data in parts
            ],
        }

    def test_patch_two_gib_moves_only_six_client_bytes(self):
        # A real deduplicated v1 file. One 16 MiB pack supplies all 128 logical chunks.
        chunk, size = 16 << 20, 2 << 30
        repo = self.server.origin.repo
        engine = self.server.origin.engine
        packer = Packer({}, repo.io.put)
        loc = packer.add(b"a" * chunk)
        packer.flush()
        rows = repo.snapshot(self.base).entries.copy()
        rows["file"] = {
            "kind": "file",
            "mode": 0o640,
            "mtime": 1,
            "size": size,
            "chunks": [loc] * (size // chunk),
        }
        base = repo.publish("main", self.base, rows, {}).id
        offset = chunk * 103 + 23
        spec = self.patch_body(base, size, size, (offset, b"edited"))
        self.assertLess(len(json.dumps(spec)), 512)
        self.assertEqual(self.json("GET", "/v1/access")["patch_max"], 4 << 20)
        self.assertNotIn("patch_bytes", self.json("GET", "/v1/meter"))
        with (
            patch.object(repo.io, "get", wraps=repo.io.get) as get,
            patch.object(repo.io, "put", wraps=repo.io.put) as put,
        ):
            # Reject read amplification before accessing any source packs.
            sparse = self.patch_body(base, size, size, *((i * chunk, b"b") for i in range(5)))
            self.request("POST", "/v1/patch", sparse, status=413)
            if engine:
                with (
                    patch.object(engine, "run", wraps=engine.run) as run,
                    patch("bridges.cloud.origin.Patch.rewrite") as rewrite,
                ):
                    reply = self.json("POST", "/v1/patch", spec)
                rewrite.assert_not_called()
                self.assertEqual(
                    [c.args[:-1] for c in run.call_args_list if c.args[0] == "patch"],
                    [("patch", "--base", base, "-b", "main", "-m", spec["message"], "--", "file")],
                )
            else:
                reply = self.json("POST", "/v1/patch", spec)
            self.request("POST", "/v1/patch", spec, status=409)
            reads = [c.args[1:] for c in get.call_args_list if c.args[0].startswith("packs/")]
            writes = [len(c.args[1]) for c in put.call_args_list if c.args[0].startswith("packs/")]
        self.assertEqual(reads, [] if engine else [(0, FRAME)])
        self.assertEqual(writes, [] if engine else [FRAME])
        self.assertEqual(reply.keys(), {"commit"})
        pin = reply["commit"]
        new = repo.snapshot(pin).entry("file")
        self.assertEqual((new["size"], new["mode"]), (size, 0o640))
        self.assertGreater(new["mtime"], 1)
        self.assertEqual(new["chunks"][:103], [loc] * 103)
        self.assertEqual(new["chunks"][-24:], [loc] * 24)
        frames = new["chunks"][103:-24]
        self.assertEqual(len(frames), chunk // FRAME)
        self.assertEqual(frames[0][1], FRAME)
        self.assertNotEqual(frames[0][2], loc[2])
        for j, frame in enumerate(frames[1:], 1):
            self.assertEqual(frame, [loc[5][j], FRAME, loc[2], j * FRAME, chunk, []])
        meter = self.json("GET", "/v1/meter")
        self.assertEqual((meter["patches"], meter["upload_bytes"], meter["patch_bytes"]), (1, 6, 6))
        self.assertEqual((meter["patch_read_bytes"], meter["patch_write_bytes"]), (FRAME, FRAME))
        self.assertEqual((meter["patch_pack_gets"], meter["patch_pack_puts"]), (1, 1))
        self.assertEqual(meter["file_bytes"], 0)
        self.restart()
        for ref, data in ((base, b"a" * 8), (pin, b"aediteda")):
            url = "/v1/file?path=file&ref=" + ref
            headers = {"Range": f"bytes={offset - 1}-{offset + 6}"}
            self.assertEqual(self.request("GET", url, headers=headers, status=206)[1], data)
        self.assertEqual(self.json("GET", "/v1/head"), reply)

    def test_patch_pages_crossing_chunks_and_truncate_regrow(self):
        initial = b"a" * FRAME
        pin = self.publish(self.spec("file", initial), initial)

        def save(keep, expected, *parts):
            nonlocal pin
            body = self.patch_body(pin, len(expected), keep, *parts)
            previous = pin
            pin = self.json("POST", "/v1/patch", body)["commit"]
            self.assertEqual(self.json("GET", "/v1/head"), {"commit": pin})
            commit = self.json("GET", "/v1/log?limit=1")["commits"][0]
            self.assertEqual((commit["parents"], commit["message"]), ([previous], body["message"]))
            self.assertEqual(self.request("GET", "/v1/file?path=file")[1], expected)

        save(FRAME, initial + b"b" * FRAME, (FRAME, b"b" * FRAME))
        appended = self.json("GET", "/v1/meter")
        self.assertEqual((appended["patch_pack_gets"], appended["patch_pack_puts"]), (0, 1))
        save(2 * FRAME, initial[:-2] + b"ABCDEF" + b"b" * (FRAME - 4), (FRAME - 2, b"ABCDEF"))
        crossed = self.json("GET", "/v1/meter")
        # Two changed source chunks fit in one output pack.
        self.assertEqual((crossed["patch_pack_gets"], crossed["patch_pack_puts"]), (2, 2))
        save(2 * FRAME, b"x" * FRAME + b"y" * FRAME, (0, b"x" * FRAME), (FRAME, b"y" * FRAME))
        save(7, b"xxxxABCDEFG" + b"\0" * 5 + b"Z", (4, b"ABCDEFG"), (16, b"Z"))
        save(12, b"xxxxABCDEFG\0")
        save(3, b"xxx" + b"\0" * 9)
        save(0, b"")
        save(0, b"\0" * 200 + b"tail", (200, b"tail"))
        save(204, b"\0" * 200 + b"tail!", (204, b"!"))
        if self.server.origin.engine:
            self.server.origin.engine.run("verify", "--history", "--", pin)

    def test_patch_grants_require_existing_file_without_links(self):
        seed = self.root / "seed"
        (seed / "work/dir").mkdir(parents=True)
        (seed / "work/dir/file").write_bytes(b"abcd")
        (seed / "work/alias").symlink_to("dir")
        (seed / "work/link").symlink_to("dir/file")
        base = self.server.origin.repo.push("main", seed, self.base).id
        self.credentials(
            "add",
            "--name",
            "editor",
            "--branch",
            "main",
            "--subtree",
            "work",
            "--output-dir",
            str(self.tokens),
        )
        body = self.patch_body(base, 4, 4, (0, b"X"), path="work/dir/file")
        self.request("POST", "/v1/patch", body, actor=None, status=401)
        self.request("POST", "/v1/patch", body, actor="viewer", status=403)
        for fields, status in (
            ({"branch": "other"}, 403),
            ({"path": "workshop/file"}, 403),
            ({"path": "work/dir"}, 409),
            ({"path": "work/link"}, 409),
            ({"path": "work/alias/file"}, 409),
            ({"path": "work/missing"}, 409),
            ({"base": self.base}, 409),
        ):
            self.request("POST", "/v1/patch", body | fields, actor="editor", status=status)
        self.assertEqual(self.json("GET", "/v1/head")["commit"], base)
        self.request("POST", "/v1/patch", body, actor="editor")
        self.assertEqual(self.request("GET", "/v1/file?path=work/dir/file")[1], b"Xbcd")

    def test_patch_strict_json_and_range_validation(self):
        pin = self.publish(self.spec("file", b"abc"), b"abc")
        body = self.patch_body(pin, 3, 3, (1, b"x"))
        part = body["parts"][0]
        for change in (
            {"branch": "../main"},
            {"path": "../file"},
            {"base": "main"},
            {"message": None},
            {"message": "fake\n\nAstra-Upload: " + "a" * 32},
            {"source": "local"},
            {"size": True},
            {"size": 1 << 63},
            {"keep": 1.0},
            {"keep": -1},
            {"size": 2},
            {"keep": 4, "size": 4},
            {"parts": []},
            {"parts": None},
            {"parts": [None]},
            {"parts": [part] * 257},
            {"parts": [part, part]},
            {"parts": [part, part | {"offset": 0}]},
            {"parts": [part | {"data": "eXk="}, part | {"offset": 2}]},
        ):
            with self.subTest(change=change):
                self.request("POST", "/v1/patch", body | change, status=400)
        for change in (
            {"offset": True},
            {"offset": -1},
            {"offset": 3},
            {"offset": 1.5},
            {"data": ""},
            {"data": False},
            {"data": "α"},
            {"data": "!!!!"},
            {"data": "eA"},
            {"data": "eA==\n"},
            {"data": "YR=="},
            {"data": "YWJj"},
            {"locator": []},
        ):
            with self.subTest(change=change):
                self.request("POST", "/v1/patch", body | {"parts": [part | change]}, status=400)
        for raw in (
            json.dumps(body).replace('"offset": 1', '"offset": 0, "offset": 1').encode(),
            b'{"parts":[' + b"{}," * 10000 + b"{}]}",
        ):
            self.request(
                "POST", "/v1/patch", raw, headers={"Content-Type": "application/json"}, status=400
            )
        self.assertEqual(self.json("GET", "/v1/head")["commit"], pin)
        self.assertEqual(self.json("GET", "/v1/meter")["upload_bytes"], 3)

    def test_patch_quotas_and_accepted_raw_limit(self):
        pin = self.publish(self.spec("file", b"a"), b"a")
        limit = self.json("GET", "/v1/access")["patch_max"]
        with patch.object(self.server.staging, "max_file", 1):
            self.request("POST", "/v1/patch", self.patch_body(pin, 2, 1), status=413)
        self.request("POST", "/v1/patch", self.patch_body(pin, 1 << 34, 1), status=413)
        self.request(
            "POST",
            "/v1/patch",
            self.patch_body(pin, 2, 1),
            headers={"Content-Length": str(BLOCK + 1)},
            status=413,
        )
        data = b"b" * limit
        excess = self.patch_body(pin, limit + 1, 1, (0, data), (limit, b"x"))
        self.request("POST", "/v1/patch", excess, status=413)
        self.request("POST", "/v1/patch", self.patch_body(pin, limit, 0, (0, data)))
        meter = self.json("GET", "/v1/meter")
        self.assertEqual((meter["patch_bytes"], meter["patch_read_bytes"]), (limit, 0))
        self.assertEqual((meter["patch_pack_gets"], meter["patch_pack_puts"]), (0, 1))
        self.assertEqual(self.request("GET", "/v1/file?path=file")[1], data)

    def test_patch_unchanged_bytes_read_once_and_emit_no_pack(self):
        pin = self.publish(self.spec("file", b"abc"), b"abc")
        body = self.patch_body(pin, 3, 3, (0, b"a"), (2, b"c"))
        self.request("POST", "/v1/patch", body)
        self.request("GET", "/v1/file?path=file")
        meter = self.json("GET", "/v1/meter")
        self.assertEqual((meter["patches"], meter["patch_bytes"]), (1, 2))
        self.assertEqual((meter["patch_read_bytes"], meter["patch_write_bytes"]), (3, 0))
        self.assertEqual((meter["patch_pack_gets"], meter["patch_pack_puts"]), (1, 0))

    def test_patch_verifies_input_even_with_warm_reader(self):
        pin = self.publish(self.spec("file", b"abc"), b"abc")
        self.assertEqual(self.request("GET", "/v1/file?path=file")[1], b"abc")
        next((self.store / "packs").glob("*/*")).write_bytes(b"bad")
        body = self.patch_body(pin, 3, 3, (1, b"B"))
        self.request("POST", "/v1/patch", body, status=502)
        self.assertEqual(self.json("GET", "/v1/head")["commit"], pin)
        self.assertNotIn("patches", self.json("GET", "/v1/meter"))

    def test_patch_conditional_race_and_lost_ack(self):
        pin = self.publish(self.spec("file", b"abc"), b"abc")
        bodies = [self.patch_body(pin, 3, 3, (1, data)) for data in (b"1", b"2")]
        with self.server.patch_slots, self.server.patch_slots:
            self.request("POST", "/v1/patch", bodies[0], status=503)
        origin = self.server.origin
        # In native mode the conditional ref update happens inside the child.
        target, method = (origin.engine, "run") if origin.engine else (origin.repo.io, "cas")
        publish = getattr(target, method)
        barrier = threading.Barrier(2, timeout=10)

        def compete(*args, **kwargs):
            if not origin.engine or args[0] == "patch":
                barrier.wait()
            return publish(*args, **kwargs)

        def post(body):
            return self.request("POST", "/v1/patch", body, status=None)[0].status

        with (
            patch.object(target, method, side_effect=compete) as racing,
            concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool,
        ):
            results = list(pool.map(post, bodies))
        self.assertEqual(
            sum(not origin.engine or c.args[0] == "patch" for c in racing.call_args_list), 2
        )
        self.assertEqual(sorted(results), [200, 409])
        winner = results.index(200)
        self.assertEqual(self.request("GET", "/v1/file?path=file")[1], (b"a1c", b"a2c")[winner])
        self.assertEqual(self.json("GET", "/v1/meter")["patches"], 1)
        head = self.json("GET", "/v1/head")["commit"]
        body = self.patch_body(head, 3, 3, (0, b"new"))

        def lost_ack(*args, **kwargs):
            result = publish(*args, **kwargs)
            if not origin.engine or args[0] == "patch":
                raise OSError("lost acknowledgment")
            return result

        with patch.object(target, method, side_effect=lost_ack):
            self.request("POST", "/v1/patch", body, status=502)
        self.request("POST", "/v1/patch", body, status=409)
        self.assertNotEqual(self.json("GET", "/v1/head")["commit"], head)
        self.assertEqual(self.request("GET", "/v1/file?path=file")[1], b"new")

    def test_auth_reload_and_scope(self):
        self.request("GET", "/healthz", actor=None)
        self.request("GET", "/v1/tree", actor=None, status=401)
        self.assertIsNone(self.json("GET", "/v1/access", actor="viewer")["branch"])
        self.assertEqual("*", self.json("GET", "/v1/access")["branch"])
        self.request("GET", "/v1/tree", actor="viewer")
        self.begin(self.spec("clip", b""), actor="viewer", status=403)
        self.credentials(
            "add",
            "--name",
            "render",
            "--branch",
            "take",
            "--allow-fork",
            "--subtree",
            "work",
            "--output-dir",
            str(self.tokens),
        )
        self.json("POST", "/v1/fork", {"branch": "take", "base": self.base}, actor="render")
        self.json(
            "POST", "/v1/fork", {"branch": "other", "base": self.base}, actor="render", status=403
        )
        self.begin(self.spec("work/clip", b"x"), actor="render", status=403)
        self.begin(self.spec("workshop/clip", b"x", branch="take"), actor="render", status=403)
        good = self.spec("work/clip", b"x", branch="take")
        key = self.stage(good, b"x", actor="render")
        self.finish(key, status=404)
        self.credentials("revoke", "--name", "render")
        self.finish(key, actor="render", status=401)
        self.assertEqual(self.base, self.json("GET", "/v1/head?ref=take")["commit"])

    def test_input_validation(self):
        for path in ("", ".", "..", "/x", "a/../b", "x//y", "nul\0", "x" * 256):
            self.begin(self.spec(path, b""), status=400)
        for patch_data in (
            {"base": "main"},
            {"size": True},
            {"extra": None},
            {"sha256": "1" * 64},
            {"message": "a\x00"},
            {"branch": "foo/other"},
        ):
            expected = 200 if "sha256" in patch_data else 400
            self.begin(self.spec("x", b"") | patch_data, status=expected)
        self.request(
            "POST",
            "/v1/uploads",
            b'{"a":1,"a":2}',
            status=400,
            headers={"Content-Type": "application/json"},
        )
        self.request("GET", "/v1/head?ref=main&ref=other", status=400)
        self.request("GET", "/v1/file?path=%FF", status=400)
        self.request("GET", "/v1/log?limit=101", status=400)
        self.request("GET", "/v1/head?ref=no-such", status=404)
        self.request("GET", "/v1/head?ref=" + "0" * 64, status=404)

    def test_ranges_and_pinning(self):
        path = "movies/A + 日 ?.mp4"
        data = random.Random(5).randbytes(BLOCK + 131)
        pin = self.publish(self.spec(path, data), data)
        url = "/v1/file?" + urlencode({"ref": pin, "path": path})
        tree = self.json("GET", "/v1/tree")
        self.assertEqual(tree["commit"], pin)
        self.assertNotIn("chunks", tree["entries"][-1])
        meta, _ = self.request("HEAD", url)
        tag = meta.getheader("ETag")
        self.assertEqual(meta.getheader("Accept-Ranges"), "bytes")
        self.assertEqual(int(meta.getheader("Content-Length")), len(data))
        self.assertEqual(meta.getheader("Content-Type"), "video/mp4")
        self.request("GET", url, status=413)
        self.request("GET", url, headers={"Range": "bytes=0-"}, status=413)
        self.request("GET", url, headers={"Range": "bytes=0-1", "If-Match": '"bad"'}, status=412)
        self.request("GET", url, headers={"If-None-Match": tag}, status=304)
        total = 0
        for span, a, b in (
            ("0-0", 0, 1),
            ("131070-131076", 131070, 131077),
            ("-17", len(data) - 17, len(data)),
            (f"{BLOCK}-", BLOCK, len(data)),
            (f"{BLOCK}-99999999", BLOCK, len(data)),
        ):
            response, body = self.request(
                "GET", url, headers={"Range": "bytes=" + span, "If-Match": tag}, status=206
            )
            self.assertEqual(body, data[a:b])
            self.assertEqual(response.getheader("Content-Range"), f"bytes {a}-{b - 1}/{len(data)}")
            self.assertEqual(response.getheader("X-Astra-SHA256"), sha(body))
            total += len(body)
        for span in ("bytes=2-1", "bytes=-0", f"bytes={len(data)}-", "bytes=0-1,3-4", "unknown"):
            invalid, _ = self.request("GET", url, status=416, headers={"Range": span})
            self.assertEqual(invalid.getheader("Content-Range"), f"bytes */{len(data)}")
        self.assertEqual(self.json("GET", "/v1/meter")["file_bytes"], total)
        newer = self.publish(self.spec(path, b"new", base=pin), b"new")
        self.assertNotEqual(pin, newer)
        self.assertEqual(
            self.request("GET", url, status=206, headers={"Range": "bytes=0-2"})[1], data[:3]
        )
        self.assertEqual(self.request("GET", url.replace(pin, "main"))[1], b"new")
        self.assertEqual(self.json("GET", "/v1/log?limit=1")["commits"][0]["parents"], [pin])

    def test_move_upload_single_commit_resume_and_stable_echo(self):
        source, path = "inbox/old", "作品/new + #1"
        pin = self.publish(self.spec(source, b"old"), b"old")
        batch = self.batch(
            pin, {"op": "mkdir", "path": "作品"}, {"op": "chmod", "path": source, "mode": 0o640}
        )
        base = self.json("POST", "/v1/apply", batch)["commit"]
        before = self.json("GET", "/v1/tree")
        data = b"updated bytes"
        spec = self.spec(path, data, base=base, move_from=source)
        start = self.begin(spec)
        key = start["id"]
        expected = {
            "id": key, "chunk_size": BLOCK, "commit": None, "offset": 0,
            "move_from": source, "path": path,
        }
        self.assertEqual(start, expected)
        first = self.put(key, 0, data[:3])
        self.assertEqual(first, expected | {"offset": 3})
        self.restart()
        self.assertEqual(self.begin(spec), first)
        expected["offset"] = len(data)
        self.assertEqual(self.put(key, 3, data[3:]), expected)
        self.assertEqual(self.json("GET", "/v1/tree"), before)
        reply = self.finish(key)
        final = reply["commit"]
        self.assertRegex(final, "^[a-f0-9]{64}$")
        self.assertEqual(reply, expected | {"commit": final})
        self.restart()
        self.assertEqual(self.begin(spec), reply)
        self.assertEqual(self.finish(key), reply)
        self.json("DELETE", "/v1/uploads/" + key, status=409)
        tip = self.json("GET", "/v1/log?limit=1")["commits"][0]
        self.assertEqual((tip["id"], tip["parents"]), (final, [base]))
        rows = {e["path"]: e for e in self.json("GET", "/v1/tree")["entries"]}
        self.assertEqual(set(rows), {"inbox", "作品", path})
        self.assertEqual(rows[path]["mode"], 0o640)
        for ref, name, value in ((base, source, b"old"), (final, path, data)):
            url = "/v1/file?" + urlencode({"ref": ref, "path": name})
            self.assertEqual(self.request("GET", url)[1], value)

    def test_move_upload_exact_paths_and_preconditions_before_allocation(self):
        source = self.root / "fixture"
        (source / "dir").mkdir(parents=True)
        (source / "dir/file").write_bytes(b"test")
        (source / "link").symlink_to("dir")
        (source / "taken").touch()
        pin = self.server.origin.repo.push("main", source, self.base).id
        before = self.json("GET", "/v1/tree")
        spec = self.spec("new", b"", base=pin, move_from="dir/file")
        for bad in (None, False, 1, {}, [], "", "..", ".", "/x", "dir//x", "a/../b", "x" * 256):
            self.begin(spec | {"move_from": bad}, status=400)
        self.begin(spec | {"source": "data"}, status=400)
        for bad in ("missing", "dir", "link", "link/file"):
            self.begin(spec | {"move_from": bad}, status=409)
        for bad in ("dir/file", "taken", "dir", "link", "link/new", "missing/new", "dir/file/new"):
            self.begin(spec | {"path": bad}, status=409)
        self.assertEqual(self.json("GET", "/v1/tree"), before)
        self.assertFalse(any((self.opts.state / "transfers").iterdir()))
        self.assertEqual(self.json("GET", "/v1/meter")["upload_bytes"], 0)

    def test_move_upload_grants_and_legacy_identity(self):
        self.credentials(
            "add", "--name", "sync", "--branch", "main",
            "--subtree", "work", "--output-dir", str(self.tokens),
        )
        pin = self.publish(self.spec("work/file", b"test"), b"test")
        legacy = self.spec("work/moved", b"x", base=pin)
        spec = legacy | {"move_from": "work/file"}
        self.begin(spec, actor="viewer", status=403)
        for update in (
            {"move_from": "workshop/file"}, {"path": "workshop/moved"}, {"branch": "other"},
        ):
            self.begin(spec | update, actor="sync", status=403)
        plain = self.begin(legacy, actor="sync")
        self.assertEqual(set(plain), {"id", "offset", "chunk_size", "commit"})
        canonical = json.dumps(legacy, separators=(",", ":"), sort_keys=True).encode()
        owner = sha((self.tokens / "sync.token").read_bytes().strip()).encode()
        self.assertEqual(plain["id"], sha(owner + b"\0" + canonical)[:32])
        key = self.begin(spec, actor="sync")["id"]
        self.assertNotEqual(key, plain["id"])
        self.put(key, 0, b"x", status=404)
        self.put(key, 0, b"x", actor="sync")
        self.credentials("revoke", "--name", "sync")
        self.finish(key, actor="sync", status=401)
        self.assertEqual(self.json("GET", "/v1/head")["commit"], pin)

    def test_move_upload_stale_write_does_not_replace_a_winner(self):
        pin = self.publish(self.spec("old", b"old"), b"old")
        spec = self.spec("new", b"mine", base=pin, move_from="old")
        key = self.stage(spec, b"nope")
        self.finish(key, status=422)
        self.assertEqual(self.begin(spec)["offset"], 0)
        self.put(key, 0, b"mine")
        winner = self.publish(self.spec("new", b"theirs", base=pin), b"theirs")
        self.finish(key, status=409)
        self.restart()
        self.finish(key, status=409)
        cancelled = self.json("DELETE", "/v1/uploads/" + key)
        self.assertEqual(cancelled, {"cancelled": True, "move_from": "old", "path": "new"})
        self.begin(spec, status=409)
        self.assertEqual(self.json("GET", "/v1/head")["commit"], winner)
        self.assertEqual(self.request("GET", "/v1/file?path=new")[1], b"theirs")
        self.assertEqual(self.request("GET", "/v1/file?path=old")[1], b"old")

    def test_move_upload_recovers_only_a_verified_move_after_lost_ack(self):
        pin = self.publish(self.spec("old", b"old"), b"old")
        spec = self.spec("moved", b"", base=pin, move_from="old")
        key = self.stage(spec, b"")
        with patch.object(self.server.staging, "_complete", side_effect=OSError()):
            self.finish(key, status=502)
        original = self.json("GET", "/v1/head")["commit"]
        winner = self.publish(self.spec("old", b"other", base=original), b"other")
        self.restart()
        snapshot_type = type(self.server.origin.repo.snapshot(original))
        lookup = snapshot_type.entry

        def missing_page(snapshot, name):
            if name == "old":
                raise Missing("metadata unavailable")
            return lookup(snapshot, name)

        with patch.object(snapshot_type, "entry", missing_page):
            self.finish(key, status=502)
        result = self.finish(key)
        self.assertEqual(result["commit"], original)
        self.assertEqual(self.begin(spec), result)
        self.assertEqual(self.json("GET", "/v1/head")["commit"], winner)

        # A matching receipt marker and correct target bytes do not prove a move.
        spec = self.spec("target", b"bytes", base=winner, move_from="old")
        key = self.stage(spec, b"bytes")
        with patch.object(self.server.origin, "publish", side_effect=OSError()):
            self.finish(key, status=502)
        fixture = self.root / "fixture"
        fixture.mkdir()
        (fixture / "old").write_bytes(b"other")
        (fixture / "target").write_bytes(b"bytes")
        message = spec["message"] + "\n\nAstra-Upload: " + key
        self.server.origin.repo.push("main", fixture, winner, message)
        self.restart()
        self.finish(key, status=409)
        self.json("DELETE", "/v1/uploads/" + key, status=409)

    def test_upload_restart_interrupted_tail_and_stable_receipt(self):
        spec = self.spec("clip", b"abcdef")
        key = self.begin(spec)["id"]
        self.put(key, 0, b"abc", checksum=sha(b"no"), status=422)
        self.put(key, 0, b"abc")
        self.put(key, 0, b"abc", status=409)
        self.finish(key, status=409)
        file = self.opts.state / "transfers" / key / "data"
        with file.open("ab") as f:
            f.write(b"unacknowledged tail")
        self.restart()
        self.assertEqual(3, self.begin(spec)["offset"])
        self.put(key, 3, b"def")
        commit = self.finish(key)["commit"]
        self.assertFalse(file.exists())
        self.restart()
        self.assertEqual(commit, self.finish(key)["commit"])
        self.assertEqual(commit, self.begin(spec)["commit"])
        self.assertEqual(b"abcdef", self.request("GET", "/v1/file?path=clip")[1])
        self.assertEqual(2, len(self.json("GET", "/v1/log")["commits"]))

    def test_recover_lost_publication_ack_after_newer_commit(self):
        spec = self.spec("clip", b"version1")
        key = self.stage(spec, b"version1")
        publish = self.server.origin.publish

        def uncertain(*args):
            publish(*args)
            raise OSError("ambiguous acknowledgment")

        with patch.object(self.server.origin, "publish", uncertain):
            self.finish(key, status=502)
        original = self.json("GET", "/v1/head")["commit"]
        self.assertNotEqual(original, self.base)
        winner = self.publish(self.spec("clip", b"version2", base=original), b"version2")
        self.restart()
        self.assertEqual(original, self.finish(key)["commit"])
        self.assertEqual(winner, self.json("GET", "/v1/head")["commit"])

    def test_empty_mismatch_quota_expiry_and_cancellation(self):
        self.server.staging.max_file = 8
        self.server.staging.max_total = 8
        self.begin(self.spec("too-big", b"123456789"), status=413)
        key = self.stage(self.spec("a", b"12345678"), b"abcdefgh")
        self.finish(key, status=422)
        self.begin(self.spec("b", b"1"), status=507)
        self.json("DELETE", "/v1/uploads/" + key)
        key = self.begin(self.spec("b", b"1"))["id"]
        self.server.staging._update(key, offset=0)
        with patch("bridges.cloud.staging.time.time", return_value=9999999999):
            self.server.staging.collect()
        self.put(key, 0, b"x", status=404)
        self.publish(self.spec("empty", b""), b"")
        self.assertEqual(self.request("GET", "/v1/file?path=empty")[1], b"")
        self.request("GET", "/v1/file?path=empty", status=416, headers={"Range": "bytes=0-0"})

    def test_competing_publications(self):
        keys = [self.stage(self.spec("r", data), data) for data in (b"left", b"right")]

        def complete(key):
            return self.request("POST", "/v1/uploads/" + key + "/commit", {}, status=None)[0].status

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(complete, keys))
            self.assertEqual([200, 409], sorted(results))
        self.restart()
        losing = keys[results.index(409)]
        winning = keys[results.index(200)]
        self.finish(losing, status=409)
        self.json("DELETE", "/v1/uploads/" + winning, status=409)
        self.assertTrue(self.json("DELETE", "/v1/uploads/" + losing)["cancelled"])
        self.assertFalse((self.opts.state / "transfers" / losing).exists())
        self.assertEqual(self.finish(winning)["commit"], self.json("GET", "/v1/head")["commit"])
        self.begin(self.spec("next", b"stale"), status=409)
        self.assertIn(self.request("GET", "/v1/file?path=r")[1], (b"left", b"right"))

    def test_private_staging(self):
        with self.assertRaises(BlockingIOError):
            Staging(self.opts.state, self.server.origin, "other")
        self.stack.close()
        with self.assertRaises(ValueError):
            Staging(self.opts.state, self.server.origin, "other")
        self.opts.state.chmod(0o755)
        with self.assertRaises(ValueError):
            Staging(self.opts.state, self.server.origin, "other")

    def test_cold_open_coalesces_and_an_unrelated_pin_keeps_serving(self):
        origin = self.server.origin
        origin.limit = 2
        pin = self.publish(self.spec("movie", b"clip"), b"clip")
        ready, release = threading.Event(), threading.Event()
        actual = origin._open_view

        def blocked(value):
            if value == pin:
                ready.set()
                self.assertTrue(release.wait(10), "reader stalled")
            return actual(value)

        with (
            patch.object(origin, "_open_view", side_effect=blocked) as opened,
            concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool,
        ):
            requests = [pool.submit(origin.tree, pin) for _ in range(4)]
            try:
                self.assertTrue(ready.wait(5))
                other = pool.submit(origin.tree, self.base)
                self.assertEqual(other.result(timeout=3)["commit"], self.base)
            finally:
                release.set()
            for request in requests:
                self.assertEqual(request.result(timeout=5)["commit"], pin)
            opened.assert_called_once_with(pin)
        with patch.object(origin.repo, "snapshot", side_effect=AssertionError("re-read pin")):
            self.assertEqual(self.json("GET", "/v1/tree?ref=" + pin)["commit"], pin)

    def test_failed_reader_releases_capacity_and_retries(self):
        origin = self.server.origin
        origin.limit = 1
        with patch.object(origin, "_open_view", side_effect=OSError()):
            self.request("GET", "/v1/tree", status=502)
        self.assertEqual(self.json("GET", "/v1/tree")["commit"], self.base)
        self.request("GET", "/v1/tree?ref=" + "f" * 64, status=404)
        self.assertEqual(self.json("GET", "/v1/tree")["commit"], self.base)

    def test_content_identity_changes_only_with_the_file_chunks(self):
        def snapshot():
            return {item["path"]: item for item in self.json("GET", "/v1/tree")["entries"]}

        path = "Movies/shot.mp4"
        copy = "Movies/second.mov"
        data = b"frame 1"
        self.base = self.publish(self.spec(path, data), data)
        tree = snapshot()
        self.assertNotIn("content_id", tree["Movies"])
        expected = sha(b"astra-content-v1\x00" + hashlib.sha256(data).digest() + len(data).to_bytes(8, "big"))
        self.assertEqual(tree[path]["content_id"], expected)
        self.base = self.publish(self.spec(copy, data), data)
        self.assertEqual(snapshot()[copy]["content_id"], expected)
        self.base = self.publish(self.spec(path, b"frame 2"), b"frame 2")
        tree = snapshot()
        self.assertEqual(tree[copy]["content_id"], expected)
        self.assertNotEqual(tree[path]["content_id"], expected)
        self.assertEqual(self.json("GET", "/v1/meter")["file_bytes"], 0)

    def test_failed_checksum_can_resume_from_zero(self):
        spec = self.spec("video", b"before")
        key = self.stage(spec, b"after!")
        self.finish(key, status=422)
        self.restart()
        self.assertEqual(self.begin(spec)["offset"], 0)
        self.put(key, 0, b"before")
        self.finish(key)
        self.assertEqual(self.request("GET", "/v1/file?path=video")[1], b"before")

    def test_cancellation_reconciles_lost_receipt(self):
        spec = self.spec("clip", b"accepted")
        key = self.stage(spec, b"accepted")
        with patch.object(self.server.staging, "_complete", side_effect=OSError()):
            self.finish(key, status=502)
        actual = self.json("GET", "/v1/head")["commit"]
        self.assertNotEqual(actual, self.base)
        self.restart()
        self.json("DELETE", "/v1/uploads/" + key, status=409)
        self.assertEqual(self.finish(key)["commit"], actual)

    def test_cleanup_failure_does_not_undo_publication(self):
        key = self.stage(self.spec("clip", b"accepted"), b"accepted")
        with patch.object(self.server.staging, "_remove", side_effect=OSError()):
            actual = self.finish(key)["commit"]
        self.assertEqual(self.json("GET", "/v1/head")["commit"], actual)
        self.assertTrue((self.opts.state / "transfers" / key).exists())
        self.server.staging.collect()
        self.assertFalse((self.opts.state / "transfers" / key).exists())
        self.assertEqual(actual, self.finish(key)["commit"])

    def test_missing_or_incomplete_ledger_preserves_uploads(self):
        key = self.stage(self.spec("clip", b"important"), b"important")
        state = self.opts.state
        data = state / "transfers" / key / "data"
        self.stack.close()
        (state / "uploads.db").rename(state / "saved.db")
        with self.assertRaises(ValueError):
            self.enter_service()
        self.assertEqual(data.read_bytes(), b"important")
        self.assertFalse((state / "uploads.db").exists())
        (state / "uploads.db").touch()
        with self.assertRaises(ValueError):
            self.enter_service()
        self.assertEqual(data.read_bytes(), b"important")
        (state / "saved.db").replace(state / "uploads.db")
        self.stack = self.enter_service()
        self.finish(key)

    def test_local_ref_spelling_must_match_grant(self):
        store = self.server.origin.repo.io.store
        from reference.driftfs.store import Conflict

        # Simulate an OS returning the contents of 'main' for an open of 'Main'.
        with patch.object(store, "get", return_value=self.base.encode()):
            with self.assertRaises(Conflict):
                store.read_ref("refs/Main")
            with self.assertRaises(Conflict):
                store.cas("refs/Main", sha(self.base.encode()), b"1" * 64)
        self.assertEqual(self.json("GET", "/v1/head")["commit"], self.base)

    def test_disallow_ambiguous_store_uris(self):
        self.stack.close()
        self.opts.store = self.opts.state.as_uri()
        with self.assertRaises(ValueError):
            self.enter_service()

    def test_damage_fails_closed(self):
        self.publish(self.spec("clip", b"original"), b"original")
        pack = next((self.store / "packs").glob("*/*"))
        pack.write_bytes(b"modified")
        self.restart()
        reply = self.json("GET", "/v1/file?path=clip", status=502)
        self.assertNotIn("modified", str(reply))


if __name__ == "__main__":
    unittest.main()
