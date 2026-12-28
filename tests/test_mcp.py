"""Exercise the real MCP stdio transport against a fresh native directory store."""

import asyncio
import base64
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path

try:
    from mcp import Client, StdioServerParameters
except ImportError:
    if __name__ == "__main__" or os.getenv("DRIFT_TEST_MCP") == "1":
        raise
    raise unittest.SkipTest("install bridges/requirements-mcp.txt for MCP tests") from None

ROOT = Path(__file__).resolve().parents[1]
BINARY = Path(os.environ.get("DRIFT_BIN", ROOT / "drift")).resolve(strict=True)
SERVER = ROOT / "bridges/agent_mcp.py"


class StdioTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.store = self.root / "private-store"
        self.src = self.root / "src"
        (self.src / "dir").mkdir(parents=True)
        (self.src / "dir/file").write_bytes(b"one")
        (self.src / "--help").write_bytes(b"literal")
        (self.src / "file\nname").write_text("résumé")
        (self.src / "link").symlink_to("dir/file")
        self.asset = bytes(range(256)) * 2048
        (self.src / "binary").write_bytes(self.asset)
        self.base = self.cli("push", self.src).decode().strip()

    def cli(self, *args):
        env = os.environ.copy()
        env.pop("DRIFT_CACHE", None)
        return subprocess.check_output(
            [BINARY, "--store", self.store, *args], env=env, cwd=self.root, timeout=20
        )

    def args(self, branch, *flags):
        return [
            str(SERVER),
            "--bin",
            str(BINARY),
            "--store",
            str(self.store),
            "--branch",
            branch,
            *flags,
        ]

    @asynccontextmanager
    async def connect(self, branch, *flags, mode="auto"):
        server = StdioServerParameters(
            command=sys.executable, args=self.args(branch, *flags), cwd=self.root
        )
        async with Client(server, read_timeout_seconds=25, mode=mode) as self.client:
            yield {tool.name: tool for tool in (await self.client.list_tools()).tools}

    async def call(self, name, args=None, error=None):
        response = await self.client.call_tool(name, args or {})
        data = response.structured_content
        self.assertIsNotNone(data, response)
        self.assertEqual(response.is_error, error is not None, data)
        self.assertEqual(data.get("error"), error, data)
        self.assertEqual(data["ok"], error is None)
        self.assertEqual(json.loads(response.content[0].text), data)
        self.assertNotIn(str(self.store), response.content[0].text)
        return data

    async def test_readonly_pages_literal_names_ranges_and_pins(self):
        async with self.connect("main", mode="legacy") as tools:
            self.assertEqual(
                set(tools), {"astra_head", "astra_stat", "astra_list", "astra_read", "astra_diff"}
            )
            for tool in tools.values():
                self.assertTrue(tool.annotations.read_only_hint)
                self.assertFalse(tool.input_schema["additionalProperties"])
            head = await self.call("astra_head")
            self.assertFalse(head["writable"])
            self.assertEqual(head["pinned"], self.base)
            names, cursor = [], None
            for _ in range(3):
                page = await self.call("astra_list", {"limit": 2, "after": cursor})
                self.assertEqual(page["revision"], self.base)
                names.extend(item["path"] for item in page["entries"])
                cursor = page["next_after"]
            self.assertIsNone(cursor)
            self.assertEqual(names, ["--help", "binary", "dir", "file\nname", "link"])
            children = await self.call("astra_list", {"path": "dir"})
            self.assertEqual(children["entries"], [{"path": "dir/file", "size": 3, "kind": "file"}])
            await self.call("astra_list", {"path": "link"}, "not_a_directory")
            self.assertEqual(
                (await self.call("astra_stat", {"path": "link"}))["target"], "dir/file"
            )
            self.assertNotIn("chunks", await self.call("astra_stat", {"path": "binary"}))
            literal = await self.call("astra_read", {"path": "--help"})
            self.assertEqual(literal["data"], "literal")
            self.assertTrue(literal["eof"])
            split = await self.call("astra_read", {"path": "file\nname", "length": 2})
            self.assertEqual(split["encoding"], "base64")
            self.assertEqual(base64.b64decode(split["data"]), "résumé".encode()[:2])
            part = await self.call(
                "astra_read",
                {
                    "path": "binary",
                    "offset": 131069,
                    "length": 9,
                    "encoding": "base64",
                },
            )
            self.assertEqual(base64.b64decode(part["data"]), self.asset[131069:131078])
            self.assertEqual(part["next_offset"], 131078)
            self.assertFalse(part["eof"])
            end = await self.call("astra_read", {"path": "binary", "offset": len(self.asset)})
            self.assertEqual((end["data"], end["eof"]), ("", True))
            await self.call("astra_apply", {}, "unknown_tool")

            # An external write changes the branch, while default reads remain pinned.
            new = (
                self.cli("replace", "dir/file", self.src / "--help", "--base", self.base)
                .decode()
                .strip()
            )
            head = await self.call("astra_head")
            self.assertEqual((head["pinned"], head["head"]), (self.base, new))
            self.assertEqual((await self.call("astra_read", {"path": "dir/file"}))["data"], "one")
            self.assertEqual((await self.call("astra_head", {"refresh": True}))["pinned"], new)
            self.assertEqual(
                (await self.call("astra_read", {"path": "dir/file"}))["data"], "literal"
            )
            self.assertEqual(
                (
                    await self.call(
                        "astra_read",
                        {
                            "path": "dir/file",
                            "revision": self.base,
                        },
                    )
                )["data"],
                "one",
            )

    async def test_metadata_budget_preserves_cursor_at_unicode_boundaries(self):
        names = ["é" * 126 + f"{i:03d}" for i in range(128)]
        folder = self.src / "many"
        folder.mkdir()
        for name in names:
            (folder / name).touch()
        self.cli("push", self.src, "--base", self.base)
        async with self.connect("main"):
            first = await self.call("astra_list", {"path": "many", "limit": 128})
            self.assertLessEqual(len(json.dumps(first["entries"])), 65536)
            self.assertIsNotNone(first["next_after"])
            second = await self.call(
                "astra_list",
                {
                    "path": "many",
                    "limit": 128,
                    "after": first["next_after"],
                    "revision": first["revision"],
                },
            )
            self.assertIsNone(second["next_after"])
            paths = [item["path"] for item in first["entries"] + second["entries"]]
            self.assertEqual(paths, ["many/" + name for name in names])

    async def test_scoped_batch_diff_and_stale_base(self):
        async with self.connect("agent", "--writable", "--fork-from", "main") as tools:
            self.assertTrue(tools["astra_apply"].annotations.destructive_hint)
            payload = b"\0\xffagent\x01"
            args = {
                "expected_base": self.base,
                "message": "--store",
                "ops": [
                    {"op": "mkdir", "path": "output"},
                    {"op": "create", "path": "output/a", "text": "résumé"},
                    {
                        "op": "replace",
                        "path": "dir/file",
                        "base64": base64.b64encode(payload).decode(),
                    },
                    {"op": "rename", "path": "output/a", "to": "output/b"},
                    {"op": "chmod", "path": "output/b", "mode": 0o600},
                    {"op": "symlink", "path": "shortcut", "target": "output/b"},
                    {"op": "delete", "path": "--help"},
                ],
            }
            write = await self.call("astra_apply", args)
            tip = write["revision"]
            self.assertEqual(write["parent"], self.base)
            self.assertEqual(self.cli("head", "agent").decode().strip(), tip)
            self.assertEqual(self.cli("head", "main").decode().strip(), self.base)
            self.assertEqual(self.cli("cat", "agent", "dir/file"), payload)
            self.assertEqual(self.cli("cat", "agent", "output/b"), "résumé".encode())
            self.assertEqual((await self.call("astra_stat", {"path": "output/b"}))["mode"], 0o600)
            self.assertEqual(
                (await self.call("astra_stat", {"path": "shortcut"}))["target"], "output/b"
            )
            first = await self.call("astra_diff", {"base": self.base, "limit": 2})
            self.assertEqual(
                first["entries"],
                [
                    {"op": "D", "path": "--help"},
                    {"op": "M", "path": "dir/file"},
                ],
            )
            second = await self.call(
                "astra_diff", {"base": self.base, "after": first["next_after"]}
            )
            self.assertEqual(
                [item["path"] for item in second["entries"]], ["output", "output/b", "shortcut"]
            )
            self.assertIsNone(second["next_after"])
            conflict = await self.call("astra_apply", args, "conflict")
            self.assertEqual((conflict["expected_base"], conflict["head"]), (self.base, tip))
            self.assertEqual(self.cli("cat", "main", "dir/file"), b"one")
            self.cli("verify", tip)

    async def test_arguments_limits_and_branch_isolation(self):
        self.cli("fork", self.base, "private")
        foreign = (
            self.cli(
                "replace", "dir/file", self.src / "--help", "-b", "private", "--base", self.base
            )
            .decode()
            .strip()
        )
        async with self.connect("agent", "--writable", "--fork-from", self.base):
            await self.call(
                "astra_read", {"revision": foreign, "path": "dir/file"}, "unknown_revision"
            )
            await self.call("astra_diff", {"base": foreign}, "unknown_revision")
            for args in [
                {"path": "../secret"},
                {"path": "/etc/passwd"},
                {"path": "dir//file"},
                {"path": "é" * 128},
                {"path": "binary", "length": 65537},
                {"path": "binary", "offset": -1},
                {"path": "binary", "length": True},
                {"path": "dir/file", "revision": "private"},
                {"path": "dir/file", "store": "/tmp"},
                {"path": "dir/file", "bin": "/bin/echo"},
            ]:
                with self.subTest(args=args):
                    await self.call("astra_read", args, "invalid_arguments")
            await self.call("astra_list", {"limit": 129}, "invalid_arguments")
            op = {"op": "put", "path": "new", "text": "ok"}
            for extra in [{"branch": "main"}, {"store": str(self.store)}, {"bin": "other"}]:
                await self.call(
                    "astra_apply",
                    {
                        "expected_base": self.base,
                        "ops": [op],
                        **extra,
                    },
                    "invalid_arguments",
                )
            for ops, error in [
                ([dict(op, source="file")], "invalid_arguments"),
                ([dict(op, path="../escaped")], "invalid_arguments"),
                ([dict(op, path="é" * 128)], "invalid_arguments"),
                ([{"op": "rename", "path": "dir", "to": "é" * 128}], "invalid_arguments"),
                (
                    [{"op": "symlink", "path": "link2", "target": "/".join(["é" * 127] * 17)}],
                    "invalid_arguments",
                ),
                ([dict(op, mode=512)], "invalid_arguments"),
                ([dict(op, base64="YQ==")], "supply_exactly_one_of_text_or_base64"),
                ([{"op": "create", "path": "out", "base64": "not base64"}], "invalid_encoding"),
                ([{"op": "symlink", "path": "x", "target": "../escape"}], "invalid_arguments"),
                ([op] * 65, "invalid_arguments"),
                ([dict(op, text="x" * 131073)] * 2, "batch_too_large"),
                ([op, {"op": "delete", "path": "missing"}], "apply_failed_check_head"),
            ]:
                await self.call("astra_apply", {"expected_base": self.base, "ops": ops}, error)
            self.assertEqual(self.cli("head", "agent").decode().strip(), self.base)
            self.assertEqual(self.cli("head", "private").decode().strip(), foreign)
            self.assertEqual(self.cli("head", "main").decode().strip(), self.base)

    async def test_competing_batches_and_conflict_reconciliation(self):
        async with self.connect("agent", "--writable", "--fork-from", self.base):

            async def write(text):
                return await self.client.call_tool(
                    "astra_apply",
                    {
                        "expected_base": self.base,
                        "ops": [
                            {"op": "replace", "path": "dir/file", "text": text},
                            {"op": "create", "path": "other", "text": text},
                        ],
                    },
                )

            results = await asyncio.gather(write("left"), write("right"))
            winner, stale = sorted(results, key=lambda r: r.is_error)
            self.assertFalse(winner.is_error)
            self.assertEqual(stale.structured_content["error"], "conflict")
            self.assertEqual(
                stale.structured_content["head"], winner.structured_content["revision"]
            )
            body = self.cli("cat", "agent", "dir/file")
            self.assertIn(body, (b"left", b"right"))
            self.assertEqual(self.cli("cat", "agent", "other"), body)
            self.assertEqual(self.cli("cat", "main", "dir/file"), b"one")

    async def test_virtual_root_batch_and_filtered_diff(self):
        scope = "projects/子"
        folder = self.src / scope
        (folder / "nested").mkdir(parents=True)
        folder.chmod(0o701)
        (folder / "--help").write_text("inside")
        (folder / "nested/code").write_text("version one")
        (folder / "shortcut").symlink_to("nested/code")
        (self.src / "projects/子-private").write_text("outside")
        base = self.cli("push", self.src, "--base", self.base).decode().strip()
        async with self.connect("agent", "--writable", "--fork-from", "main", "--subtree", scope):
            root = await self.call("astra_stat", {"path": ""})
            self.assertEqual((root["kind"], root["mode"], root["path"]), ("dir", 0o701, ""))
            listing = await self.call("astra_list")
            self.assertEqual(
                [e["path"] for e in listing["entries"]], ["--help", "nested", "shortcut"]
            )
            inner = await self.call("astra_list", {"path": "nested"})
            self.assertEqual(inner["entries"][0]["path"], "nested/code")
            self.assertEqual((await self.call("astra_read", {"path": "--help"}))["data"], "inside")
            self.assertEqual(
                (await self.call("astra_stat", {"path": "shortcut"}))["target"], "nested/code"
            )
            await self.call("astra_read", {"path": "shortcut"}, "command_failed")
            await self.call("astra_list", {"path": "shortcut"}, "not_a_directory")
            await self.call("astra_read", {"path": "binary"}, "command_failed")
            await self.call("astra_stat", {"path": "projects/子-private"}, "command_failed")
            await self.call("astra_list", {"subtree": ""}, "invalid_arguments")
            await self.call("astra_read", {"path": "../子-private"}, "invalid_arguments")
            long_path = "/".join(["x" * 255] * 16)
            await self.call("astra_read", {"path": long_path}, "path_too_long")
            await self.call(
                "astra_apply",
                {
                    "expected_base": base,
                    "ops": [{"op": "rename", "path": "nested", "to": long_path}],
                },
                "path_too_long",
            )
            for op in [
                {"op": "delete", "path": ""},
                {"op": "rename", "path": "--help", "to": "../escaped"},
                {"op": "rename", "path": "../子-private", "to": "leak"},
                {"op": "symlink", "path": "leak", "target": "../子-private"},
            ]:
                await self.call(
                    "astra_apply", {"expected_base": base, "ops": [op]}, "invalid_arguments"
                )
            await self.call(
                "astra_apply",
                {
                    "expected_base": base,
                    "ops": [{"op": "create", "path": "shortcut/x", "text": "invalid"}],
                },
                "apply_failed_check_head",
            )

            write = await self.call(
                "astra_apply",
                {
                    "expected_base": base,
                    "ops": [
                        {"op": "replace", "path": "nested/code", "text": "version two"},
                        {"op": "rename", "path": "nested", "to": "moved"},
                        {"op": "create", "path": "moved/new", "text": "new"},
                        {"op": "chmod", "path": "moved/new", "mode": 0o600},
                        {"op": "delete", "path": "shortcut"},
                        {"op": "symlink", "path": "shortcut", "target": "moved/new"},
                        {"op": "delete", "path": "--help"},
                    ],
                },
            )
            tip = write["revision"]
            self.assertEqual(self.cli("cat", tip, scope + "/moved/code"), b"version two")
            self.assertEqual(self.cli("cat", tip, scope + "/moved/new"), b"new")
            self.assertEqual(self.cli("cat", "--", tip, "--help"), b"literal")
            self.assertEqual(self.cli("cat", tip, "projects/子-private"), b"outside")
            self.assertEqual(self.cli("head", "main").decode().strip(), base)
            self.assertEqual(
                (await self.call("astra_stat", {"path": "shortcut"}))["target"], "moved/new"
            )
            self.assertEqual((await self.call("astra_stat", {"path": "moved/new"}))["mode"], 0o600)

            # An update to a sibling with the same prefix advances the branch,
            # but the name cannot appear in a diff or a pagination cursor.
            external = (
                self.cli(
                    "replace",
                    "projects/子-private",
                    self.src / "--help",
                    "-b",
                    "agent",
                    "--base",
                    tip,
                )
                .decode()
                .strip()
            )
            await self.call("astra_head", {"refresh": True})
            hidden = await self.call("astra_diff", {"base": tip})
            self.assertEqual((hidden["entries"], hidden["next_after"]), ([], None))
            self.assertEqual(hidden["revision"], external)
            changed, cursor = [], None
            for _ in range(10):
                page = await self.call("astra_diff", {"base": base, "limit": 2, "after": cursor})
                self.assertNotIn("projects", json.dumps(page))
                changed.extend(item["path"] for item in page["entries"])
                cursor = page["next_after"]
                if cursor is None:
                    break
            self.assertIsNone(cursor)
            self.assertEqual(
                changed,
                ["--help", "moved", "moved/code", "moved/new", "nested", "nested/code", "shortcut"],
            )

    async def test_changed_subtree_is_never_admitted(self):
        async with self.connect("main", "--writable", "--subtree", "dir"):
            (self.src / "dir/file").unlink()
            (self.src / "dir").rmdir()
            (self.src / "outside").mkdir()
            (self.src / "outside/file").write_text("secret")
            tip = self.base
            for kind in ("missing", "link", "file"):
                if kind == "link":
                    (self.src / "dir").symlink_to("outside")
                elif kind == "file":
                    (self.src / "dir").unlink()
                    (self.src / "dir").write_text("secret")
                tip = self.cli("push", self.src, "--base", tip).decode().strip()
                await self.call("astra_head", {"refresh": True}, "subtree_unavailable")
                await self.call("astra_stat", {"revision": tip, "path": ""}, "unknown_revision")
                await self.call("astra_diff", {"base": tip}, "unknown_revision")
                await self.call("astra_read", {"revision": tip, "path": "file"}, "unknown_revision")
                ops = [{"op": "create", "path": "new", "text": "payload"}]
                await self.call(
                    "astra_apply", {"expected_base": tip, "ops": ops}, "unknown_revision"
                )
                conflict = await self.call(
                    "astra_apply", {"expected_base": self.base, "ops": ops}, "conflict"
                )
                self.assertIsNone(conflict["head"])
                self.assertEqual(conflict["pinned"], self.base)
                self.assertEqual((await self.call("astra_read", {"path": "file"}))["data"], "one")
                self.assertEqual(self.cli("head", "main").decode().strip(), tip)

            (self.src / "dir").unlink()
            (self.src / "dir").mkdir()
            (self.src / "dir/file").write_text("restored")
            restored = self.cli("push", self.src, "--base", tip).decode().strip()
            head = await self.call("astra_head", {"refresh": True})
            self.assertEqual(head["pinned"], restored)
            self.assertEqual((await self.call("astra_read", {"path": "file"}))["data"], "restored")

    def test_launcher_refuses_implicit_writes_and_existing_forks(self):
        for args in [
            self.args("implicit", "--fork-from", "main"),
            self.args("main", "--writable", "--fork-from", self.base),
            self.args(self.base, "--writable"),
            self.args("main", "--subtree", ""),
            self.args("main", "--subtree", "../dir"),
            self.args("main", "--subtree", "dir/file"),
            self.args("main", "--subtree", "link"),
            self.args("implicit", "--writable", "--fork-from", "main", "--subtree", "missing"),
            self.args("implicit", "--writable", "--fork-from", self.base, "--subtree", "link"),
        ]:
            result = subprocess.run(
                [sys.executable, *args],
                check=False,
                capture_output=True,
                input=b"",
                cwd=self.root,
                timeout=20,
            )
            self.assertEqual(result.returncode, 2)
            self.assertNotIn(str(self.store).encode(), result.stderr)
        self.assertFalse((self.store / "refs/implicit").exists())
        self.assertEqual(self.cli("head", "main").decode().strip(), self.base)


if __name__ == "__main__":
    unittest.main(verbosity=2)
