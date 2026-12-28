"""Exercise the portable agent CLI over real loopback HTTP without a store or a VM."""

import contextlib
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts import astra_auth, astra_gateway

CLI = ROOT / "scripts/astra.py"
TOKEN = "astra_v1_" + "0" * 64
BASE = "a" * 64
NEXT = "b" * 64
VIDEO = "renders/scene + 1 #2.mp4"
SIZE = (1 << 31) + 4096
TEXT = "notes/彩色 & light.md"
FILE = b"scene settings\n"


def video(start, length):
    row = bytes(range(256))
    pos = start % 256
    return (row * (length // 256 + 2))[pos : pos + length]


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def send(self, obj, code=200, length=None, **headers):
        data = obj if isinstance(obj, bytes) else json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(data) if length is None else length))
        for key, value in headers.items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def upload_status(self, spec, status, phase):
        if "move_from" in spec and self.server.fault != "missing-" + phase:
            status = dict(status, move_from=spec["move_from"], path=spec["path"])
            if self.server.fault == "wrong-" + phase:
                status["move_from" if phase in ("init", "commit") else "path"] = "wrong"
            if self.server.fault == "unchanged-commit" and phase == "commit":
                status["commit"] = spec["base"]
        return self.send(status)

    def request_api(self):
        state = self.server
        url = urlsplit(self.path)
        query = dict(parse_qsl(url.query))
        raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        state.calls.append((self.command, url.path, query))
        if self.headers.get("Authorization") != "Bearer " + TOKEN:
            return self.send({"error": "wrong credentials"}, 401)
        if state.fault == "redirect":
            return self.send({}, 302, Location=state.url + "/unauthorized")
        if state.fault == "secret":
            return self.send({"error": TOKEN + "\033[2J"}, 403)
        ref = query.get("ref", "main")
        pin = state.branches.get(ref, ref)
        if url.path == "/v1/head":
            return self.send({"commit": pin})
        if url.path == "/v1/branches":
            return self.send({"branches": sorted(state.branches)})
        if url.path == "/v1/meter":
            return self.send({"file_bytes": sum(r[3] for r in state.ranges)})
        if url.path == "/v1/fork":
            request = json.loads(raw)
            state.branches[request["branch"]] = request["base"]
            return self.send({"commit": request["base"]}, 201)
        if url.path == "/v1/log":
            return self.send({"commits": [{"id": pin, "parents": [], "message": "test"}]})
        if url.path == "/v1/tree":
            entries = [
                {"kind": "dir", "path": "notes"},
                {"kind": "file", "path": TEXT, "size": len(FILE)},
                {"kind": "file", "path": "notes/zero", "size": 0},
                {"kind": "file", "path": "notes.bak", "size": 100},
                {"kind": "link", "path": "latest"},
                {"kind": "dir", "path": "renders"},
                {"kind": "file", "path": VIDEO, "size": SIZE},
            ]
            if state.fault == "path":
                entries.append({"kind": "file", "path": "notes/../../outside", "size": 1})
            if state.fault == "pin":
                pin = NEXT
            return self.send({"commit": pin, "entries": entries})
        if url.path == "/v1/file":
            name = query["path"]
            tag = '"' + pin + '"'
            size = SIZE if name == VIDEO else len(FILE)
            if self.command == "HEAD":
                state.branches["main"] = NEXT
                return self.send(b"", length=size, ETag=tag, **{"X-Astra-Commit": pin})
            match = re.fullmatch("bytes=([0-9]+)-([0-9]+)", self.headers.get("Range", ""))
            if not match:
                return self.send({}, 400)
            start, end = map(int, match.groups())
            count = end - start + 1
            if not 1 <= count <= 8 << 20 or end >= size:
                return self.send({}, 416)
            state.ranges.append((pin, name, start, count, self.headers.get("If-Match")))
            if state.fault == "drop-get":
                state.fault = None
                self.close_connection = True
                return
            data = video(start, count) if name == VIDEO else FILE[start : end + 1]
            if state.fault == "etag":
                tag = '"changed"'
            if state.fault == "weak":
                tag = "W/" + tag
            if state.fault == "range":
                end += 1
            if state.fault == "full":
                return self.send(b"", 200, length=SIZE, ETag=tag)
            if state.fault == "short":
                data = data[:-1]
            headers = {
                "ETag": tag,
                "Content-Range": f"bytes {start}-{end}/{size}",
                "X-Astra-Commit": "wrong" if state.fault == "commit" else pin,
                "X-Astra-SHA256": hashlib.sha256(data).hexdigest(),
            }
            if state.fault == "corrupt":
                data = b"x" * len(data)
            return self.send(data, 206, **headers)
        if url.path == "/v1/uploads":
            spec = json.loads(raw)
            if "move_from" in spec and state.fault == "legacy":
                return self.send({"error": "unexpected upload field"}, 400)
            uid = hashlib.sha256(raw).hexdigest()[:32]
            phase = "resume" if uid in state.uploads else "init"
            if uid not in state.uploads:
                if state.branches[spec["branch"]] != spec["base"]:
                    return self.send({"error": "stale base"}, 409)
                state.uploads[uid] = (
                    spec,
                    bytearray(),
                    {"id": uid, "chunk_size": 16, "offset": 0, "commit": None},
                )
            status = state.uploads[uid][-1]
            if state.fault == "oversize":
                return self.send(dict(status, chunk_size=10 << 20))
            return self.upload_status(spec, status, phase)
        if url.path.startswith("/v1/uploads/"):
            uid = url.path.split("/")[3]
            spec, data, status = state.uploads[uid]
            if self.command == "DELETE":
                if status["commit"]:
                    return self.send({"error": "already published"}, 409)
                del state.uploads[uid]
                return self.send({"cancelled": True})
            if self.command == "PUT":
                offset = int(query["offset"])
                if state.fault == "fail-second" and offset > 0:
                    return self.send({"error": "stop here"}, 507)
                if (
                    offset != len(data)
                    or self.headers.get("X-Astra-SHA256") != hashlib.sha256(raw).hexdigest()
                ):
                    return self.send({"error": "bad block"}, 409)
                state.offsets.append(offset)
                data += raw
                status["offset"] = len(data)
                if state.fault == "mutate":
                    os.utime(state.source, (1, 1))
                if state.fault in ("drop-put", "drop-bad-resume"):
                    state.fault = "drop-commit" if state.fault == "drop-put" else "wrong-resume"
                    self.close_connection = True
                    return
            else:
                if hashlib.sha256(data).hexdigest() != spec["sha256"] or len(data) != spec["size"]:
                    return self.send({"error": "bad file digest"}, 422)
                if state.fault == "conflict":
                    state.branches[spec["branch"]] = NEXT
                if state.branches[spec["branch"]] != spec["base"]:
                    return self.send({"error": "stale base"}, 409)
                state.commits += 1
                state.branches[spec["branch"]] = status["commit"] = NEXT
                if state.fault == "drop-commit":
                    self.close_connection = True
                    return
            return self.upload_status(spec, status, "put" if self.command == "PUT" else "commit")
        return self.send({}, 404)

    do_GET = do_HEAD = do_POST = do_PUT = do_DELETE = request_api


class AgentClient(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.work = Path(scratch.name)
        self.token = self.work / "token"
        self.token.write_text(TOKEN + "\n")
        self.token.chmod(0o600)
        self.server = state = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        state.url = f"http://127.0.0.1:{state.server_port}"
        state.branches = {"main": BASE}
        state.fault = None
        state.calls, state.ranges = [], []
        state.source = self.work / "source"
        state.uploads, state.offsets, state.commits = {}, [], 0
        thread = threading.Thread(target=state.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(state.server_close)
        self.addCleanup(thread.join, 2)
        self.addCleanup(state.shutdown)
        self.env = dict(
            os.environ, ASTRA_URL=state.url, ASTRA_BRANCH="main", ASTRA_TOKEN_FILE=str(self.token)
        )

    def cli(self, *args, status=0):
        run = subprocess.run(
            [sys.executable, CLI, *args],
            check=False,
            env=self.env,
            cwd=self.work,
            capture_output=True,
            timeout=15,
        )
        self.assertNotIn(TOKEN.encode(), run.stderr + run.stdout)
        self.assertNotIn(b"Traceback", run.stderr)
        self.assertEqual(run.returncode, status, (args, run.stderr))
        return run.stdout

    def test_refs(self):
        self.cli("head", "", status=1)
        self.cli("get", VIDEO, "--ref", "", status=1)
        self.assertEqual(self.server.calls, [])
        self.assertEqual(self.cli("head").strip().decode(), BASE)
        self.assertEqual(self.cli("fork", "agent").strip().decode(), BASE)
        self.assertEqual(json.loads(self.cli("branches"))["branches"], ["agent", "main"])
        self.assertEqual(json.loads(self.cli("log", "agent", "-n", "4"))["commits"][0]["id"], BASE)
        listing = json.loads(self.cli("ls", "notes"))
        self.assertEqual([e["path"] for e in listing["entries"]], ["notes", TEXT, "notes/zero"])
        self.assertEqual(self.server.ranges, [])

    def test_sparse_clone_uses_pin_and_budget_before_payload(self):
        self.assertEqual(json.loads(self.cli("clone", "work"))["bytes"], 0)
        clone = self.work / "work"
        self.assertEqual(list(clone.iterdir()), [clone / ".astra.json"])
        self.assertNotIn(TOKEN, (clone / ".astra.json").read_text())
        self.server.branches["main"] = NEXT
        self.cli("pull", "work", "--only", "renders", "--max-bytes", "1024", status=1)
        self.assertEqual(self.server.ranges, [])
        result = json.loads(self.cli("pull", "work", "--only", "notes", "--only", TEXT))
        self.assertEqual(result, {"commit": BASE, "files": 2, "bytes": len(FILE)})
        self.assertEqual(self.server.ranges, [(BASE, TEXT, 0, len(FILE), None)])
        self.assertEqual((clone / TEXT).read_bytes(), FILE)
        self.assertEqual((clone / "notes/zero").read_bytes(), b"")
        self.assertFalse((clone / "renders").exists())
        self.cli("checkout", "export", "--ref", BASE, "--only", TEXT)
        self.assertFalse((self.work / "export/.astra.json").exists())
        self.assertEqual((self.work / "export" / TEXT).read_bytes(), FILE)

    def test_link_pins_without_fetching_bytes_or_disclosing_origin(self):
        url = self.cli("link", VIDEO, "--at", "72.96").decode().strip()
        self.assertEqual(url, f"astrafs://view/{BASE}?path=renders%2Fscene%20%2B%201%20%232.mp4&at=72.96")
        self.assertEqual(self.server.branches["main"], NEXT)
        text_link = self.cli("link", TEXT, "--ref", BASE).decode().strip()
        self.assertEqual(dict(parse_qsl(urlsplit(text_link).query)), {"path": TEXT})
        self.assertEqual(urlsplit(text_link).path, "/" + BASE)
        self.assertEqual(self.server.ranges, [])
        self.cli("link", TEXT, "--at", "1", status=1)
        for arg in ("-1", "nan", "1.0&host=example", "3600000", "1.0000001"):
            self.cli("link", VIDEO, "--at", arg, status=1)

    def test_large_seek_pinned_before_branch_moves(self):
        start = SIZE - 37
        actual = self.cli("get", VIDEO, "--offset", str(start), "--length", "37")
        self.assertEqual(actual, video(start, 37))
        self.assertEqual(self.server.ranges, [(BASE, VIDEO, start, 37, '"' + BASE + '"')])
        self.cli("get", VIDEO, "--offset", str(start), "--length", "38", status=1)
        self.cli("get", VIDEO, "--offset", "-1", status=1)
        self.cli("get", VIDEO, "--max-bytes", "16", status=1)
        self.assertEqual(len(self.server.ranges), 1)
        self.assertEqual(json.loads(self.cli("meter"))["file_bytes"], 37)

    def test_read_reconnect_and_multiblock(self):
        self.server.fault = "drop-get"
        length = (8 << 20) + 17
        self.cli("get", VIDEO, "--ref", BASE, "--length", str(length), "-o", "result")
        self.assertEqual((self.work / "result").read_bytes(), video(0, length))
        self.assertEqual([r[3] for r in self.server.ranges], [8 << 20, 8 << 20, 17])

    def test_never_materializes_incorrect_range(self):
        for fault in ("etag", "weak", "full", "range", "short", "commit", "corrupt"):
            with self.subTest(fault=fault):
                self.server.fault = fault
                self.cli("get", VIDEO, "--length", "16", "-o", "result", status=1)
                self.assertEqual(list(self.work.iterdir()), [self.token])

    def test_links_paths_and_existing_output(self):
        self.cli("clone", "clone")
        clone = self.work / "clone"
        (clone / "notes").symlink_to(self.work)
        self.cli("pull", clone, "--only", TEXT, status=1)
        self.assertFalse((self.work / Path(TEXT).name).exists())
        self.cli("pull", clone, "--only", "latest", status=1)
        self.cli("get", TEXT, "-o", self.token, status=1)
        self.assertEqual(self.token.read_text(), TOKEN + "\n")
        for fault in ("path", "pin"):
            self.server.fault = fault
            self.cli("checkout", "bad", "--ref", BASE, "--only", "notes", status=1)
            self.assertFalse((self.work / "bad").exists())
        self.assertEqual(self.server.ranges, [])

    def test_credentials_stay_on_origin(self):
        for url in (
            "http://example.org",
            self.server.url + "/folder",
            self.server.url + "?token",
            self.server.url.replace("://", "://person@"),
            "http://localhost.example.org",
        ):
            self.env["ASTRA_URL"] = url
            self.cli("head", status=1)
        self.env["ASTRA_URL"] = self.server.url
        self.token.chmod(0o644)
        self.cli("head", status=1)
        self.token.chmod(0o600)
        self.token.write_text("unrelated-file")
        self.cli("head", status=1)
        self.token.write_text(TOKEN)
        self.assertEqual(self.server.calls, [])
        self.server.fault = "redirect"
        self.cli("head", status=1)
        self.assertEqual(len(self.server.calls), 1)
        self.server.fault = "secret"
        self.cli("head", status=1)

    def test_push_lost_block_and_commit_ack_and_exact_retry(self):
        state = self.server
        state.source.write_bytes(b"upload" * 6)
        state.fault = "drop-put"
        args = ("push", state.source, VIDEO, "--base", BASE, "-m", "Agent render")
        for _ in range(2):
            self.assertEqual(self.cli(*args).decode().strip(), NEXT)
        self.assertEqual(state.commits, 1)
        self.assertEqual(state.offsets, [0, 16, 32])
        spec, data, _ = next(iter(state.uploads.values()))
        self.assertEqual(spec["message"], "Agent render")
        self.assertEqual(spec["path"], VIDEO)
        self.assertEqual(data, state.source.read_bytes())

    def test_move_requires_distinct_paths_and_an_explicit_pin(self):
        state = self.server
        state.source.write_bytes(b"finished")
        command = ("push", state.source, VIDEO, "--move-from")
        self.cli(*command, TEXT, status=1)
        for bad in ("", VIDEO, "../clip", "/clip", "dir//file"):
            self.cli(*command, bad, "--base", BASE, status=1)
        self.assertEqual(state.calls, [])

    def test_move_stops_on_missing_or_wrong_echo_without_falling_back(self):
        state = self.server
        state.source.write_bytes(b"more than one block")
        for fault, offsets in (
            ("legacy", []),
            ("missing-init", []),
            ("wrong-init", []),
            ("wrong-put", [0]),
            ("drop-bad-resume", [0]),
            ("wrong-commit", [0, 16]),
            ("unchanged-commit", [0, 16]),
        ):
            with self.subTest(fault=fault):
                state.fault = fault
                state.offsets.clear()
                state.branches["main"] = BASE
                command = ("push", state.source, VIDEO, "--move-from", TEXT, "--base", BASE)
                self.assertEqual(self.cli(*command, "-m", fault, status=1), b"")
                self.assertEqual(state.offsets, offsets)
        self.assertEqual(state.commits, 2)
        self.assertTrue(all(spec["move_from"] == TEXT for spec, *_ in state.uploads.values()))
        self.assertTrue(all(path.startswith("/v1/uploads") for _, path, _ in state.calls))

    def test_move_recovers_lost_block_and_commit_acks_at_clone_pin(self):
        state = self.server
        self.cli("clone", "job")
        state.source.write_bytes(b"upload" * 6)
        state.fault = "drop-put"
        args = ("push", state.source, "notes/moved", "--move-from", TEXT, "--base-from", "job")
        for _ in range(2):
            self.assertEqual(self.cli(*args).decode().strip(), NEXT)
        self.assertEqual((state.commits, state.offsets), (1, [0, 16, 32]))
        spec, data, _ = next(iter(state.uploads.values()))
        self.assertEqual((spec["move_from"], spec["path"], spec["base"]), (TEXT, "notes/moved", BASE))
        self.assertEqual(data, state.source.read_bytes())

    def test_push_from_clone_retries_same_receipt_but_rejects_a_stale_edit(self):
        state = self.server
        self.cli("clone", "job")
        self.cli("fork", "agent", "--base", BASE)
        self.cli("pull", "job", "--only", TEXT)
        source = self.work / "job" / TEXT
        source.write_bytes(b"edited")
        state.calls.clear()
        args = ("-b", "agent", "push", source, TEXT, "--base-from", "job")
        self.cli(*args, "--base", BASE, status=2)
        for _ in range(2):
            self.assertEqual(self.cli(*args).decode().strip(), NEXT)
        source.write_bytes(b"different edit")
        self.cli(*args, status=3)
        self.assertEqual(state.commits, 1)
        self.assertEqual(state.offsets, [0])
        self.assertEqual(state.branches, {"main": BASE, "agent": NEXT})
        self.assertTrue(all(path.startswith("/v1/uploads") for _, path, _ in state.calls))

    def test_push_from_clone_checks_origin_permissions_and_tree_before_contacting_gateway(self):
        state = self.server
        state.source.write_bytes(b"local")
        self.cli("clone", "job")
        pin = self.work / "job" / ".astra.json"
        metadata = json.loads(pin.read_bytes())
        state.calls.clear()
        args = ("push", state.source, TEXT, "--base-from", "job")
        pin.chmod(0o644)
        self.cli(*args, status=1)
        pin.chmod(0o600)
        pin.write_text(json.dumps(dict(metadata, origin="https://other.invalid")))
        self.cli(*args, status=1)
        self.cli("pull", "job", "--only", TEXT, status=1)
        metadata["tree"]["entries"][0]["path"] = "../unsafe"
        pin.write_text(json.dumps(metadata))
        self.cli(*args, status=1)
        self.assertEqual(state.calls, [])

    def test_retry_from_new_process(self):
        state = self.server
        state.source.write_bytes(b"a" * 30)
        state.fault = "fail-second"
        args = ("push", state.source, TEXT, "--base", BASE)
        self.cli(*args, status=1)
        self.assertEqual(state.offsets, [0])
        state.fault = None
        self.cli(*args)
        self.assertEqual(state.offsets, [0, 16])
        self.assertEqual(state.commits, 1)

    def test_cancel_unpublished_only(self):
        state = self.server
        state.source.write_bytes(b"x" * 17)
        state.fault = "fail-second"
        args = ("push", state.source, TEXT, "--base", BASE)
        self.cli(*args, status=1)
        uid = next(iter(state.uploads))
        self.assertTrue(json.loads(self.cli("cancel", uid))["cancelled"])
        self.assertEqual(state.uploads, {})
        state.fault = None
        self.cli(*args)
        self.cli("cancel", uid, status=3)

    def test_races_and_invalid_uploads(self):
        state = self.server
        state.source.write_bytes(b"replacement")
        self.cli("push", self.token, "wrong", "--base", BASE, status=1)
        self.cli("push", state.source, "bad", "--base", NEXT, status=3)
        state.fault = "oversize"
        self.cli("push", state.source, "bad", status=1)
        self.assertEqual(state.offsets, [])
        state.fault = "mutate"
        self.cli("push", state.source, VIDEO, status=1)
        state.fault = "conflict"
        self.cli("push", state.source, TEXT, status=3)
        self.assertEqual(state.commits, 0)

    def test_empty_upload_on_branch(self):
        self.server.source.touch()
        self.cli("fork", "renders", "--base", BASE)
        self.cli("-b", "renders", "push", self.server.source, "sentinel")
        self.assertEqual(self.server.branches, {"renders": NEXT, "main": BASE})
        self.assertEqual(self.server.offsets, [])

    @contextlib.contextmanager
    def real_gateway(self):
        auth = str(self.work / "clients.json")
        tokens = self.work / "keys"
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(
                astra_auth.main(["init", "--auth-file", auth, "--output-dir", str(tokens)]), 0
            )
        engine = ["--bin", os.environ["DRIFT_BIN"]] if os.getenv("DRIFT_BIN") else ["--reference"]
        args = astra_gateway.options(
            engine
            + [
                "--auth-file",
                auth,
                "--store",
                str(self.work / "objects"),
                "--state",
                str(self.work / "state"),
                "--port",
                "0",
                "--init",
            ]
        )
        with contextlib.ExitStack() as resources:
            server = resources.enter_context(astra_gateway.serve(args))
            thread = threading.Thread(target=server.serve_forever, args=(0.02,))
            thread.start()
            resources.callback(thread.join, 5)
            resources.callback(server.shutdown)
            self.env.update(
                ASTRA_URL=f"http://127.0.0.1:{server.server_port}",
                ASTRA_TOKEN_FILE=str(tokens / "agent.token"),
            )
            yield tokens

    def test_real_gateway_round_trip(self):
        with self.real_gateway() as tokens:
            grant = json.loads(self.cli("access"))
            self.assertEqual(grant["branch"], "*")
            self.assertGreaterEqual(grant["max_upload"], SIZE)
            base = self.cli("head").decode().strip()
            self.cli("fork", "shots", "--base", base)
            self.env["ASTRA_BRANCH"] = "shots"
            content = video(32, (8 << 20) + 527)
            self.server.source.write_bytes(content)
            publish = ("push", self.server.source, VIDEO, "--base", base)
            pin = self.cli(*publish)
            self.assertEqual(self.cli(*publish), pin)
            self.assertEqual(self.cli("head"), pin)
            self.assertEqual(self.cli("head", "main").decode().strip(), base)
            self.cli("push", self.server.source, TEXT, "--base", base, status=3)
            self.env["ASTRA_TOKEN_FILE"] = str(tokens / "viewer.token")
            self.assertIsNone(json.loads(self.cli("access"))["branch"])
            self.cli("push", self.server.source, TEXT, status=1)
            self.cli("clone", "clone")
            before = json.loads(self.cli("meter"))
            self.assertEqual(before["file_bytes"], 0)
            self.assertEqual(before["upload_bytes"], len(content))
            self.assertEqual(
                self.cli("get", VIDEO, "--offset", str(len(content) - 37)), content[-37:]
            )
            self.assertEqual(json.loads(self.cli("meter"))["file_bytes"], 37)
            self.cli("pull", "clone", "--only", VIDEO)
            self.assertEqual((self.work / "clone" / VIDEO).read_bytes(), content)

    def test_real_gateway_move_from_clone_is_one_scoped_commit(self):
        with self.real_gateway() as tokens:
            main = self.cli("head").decode().strip()
            self.cli("fork", "shots", "--base", main)
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(astra_auth.main([
                    "add", "--name", "editor", "--branch", "shots", "--subtree", "renders",
                    "--auth-file", str(self.work / "clients.json"), "--output-dir", str(tokens),
                ]), 0)
            self.env.update(ASTRA_BRANCH="shots", ASTRA_TOKEN_FILE=str(tokens / "editor.token"))
            source, target = self.server.source, "renders/final + 彩色.mp4"
            source.write_bytes(b"old")
            pin = self.cli("push", source, VIDEO, "--base", main).decode().strip()
            self.cli("clone", "job")
            data = video(17, (8 << 20) + 37)
            source.write_bytes(data)
            command = ("push", source, target, "--move-from", VIDEO)
            before = json.loads(self.cli("meter"))
            tip = self.cli(*command, "--base-from", "job")
            self.assertEqual(self.cli(*command, "--base", pin), tip)
            after = json.loads(self.cli("meter"))
            self.assertEqual(after["upload_bytes"] - before["upload_bytes"], len(data))
            self.assertEqual(after["file_bytes"], before["file_bytes"])
            self.assertEqual(self.cli("head"), tip)
            self.assertEqual(self.cli("head", "main").decode().strip(), main)
            self.assertEqual(json.loads(self.cli("log", "-n", "1"))["commits"][0]["parents"], [pin])
            self.assertEqual(self.cli("get", VIDEO, "--ref", pin), b"old")
            self.cli("get", VIDEO, status=1)
            self.assertEqual(self.cli("get", target, "--offset", str(len(data) - 41)), data[-41:])
            source.write_bytes(b"different")
            self.cli(*command, "--base-from", "job", status=3)
            self.assertEqual(self.cli("head"), tip)

    @unittest.skipUnless(os.getenv("DRIFT_BIN"), "native merge and promotion require DRIFT_BIN")
    def test_native_review_of_two_commit_video(self):
        def drift(*args, status=0):
            run = subprocess.run(
                [Path(os.environ["DRIFT_BIN"]).resolve(), "--store", self.work / "objects", *args],
                env={"PATH": os.defpath},
                cwd=self.work,
                check=False,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(run.returncode, status, (args, run.stderr))
            return run.stdout.strip()

        with self.real_gateway() as tokens:
            base = drift("head", "main")
            drift("fork", base, "shots")
            drift("fork", base, "review")
            auth = ["--auth-file", str(self.work / "clients.json"), "--output-dir", str(tokens)]
            grant = ["--name", "worker", "--branch", "shots", "--subtree", "renders"]
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(astra_auth.main(["add", *auth, *grant]), 0)
            self.env.update(ASTRA_BRANCH="shots", ASTRA_TOKEN_FILE=str(tokens / "worker.token"))
            # Reproduce the publisher's two separate uploads without requiring an encoder.
            source = self.server.source
            source.write_bytes(b"original")
            for branch in ("main", "review"):
                self.cli("-b", branch, "push", source, VIDEO, "--base", base, status=1)
            original = self.cli("push", source, VIDEO, "--base", base).decode().strip()
            (entry,) = json.loads(self.cli("ls", VIDEO, "--ref", original))["entries"]
            preview = f"renders/.astra-previews/{entry['content_id']}.mp4"
            source.write_bytes(b"viewing copy")
            tip = self.cli("push", source, preview, "--base", original).decode().strip()
            self.cli("push", source, "renders/later", "--base", tip)
            self.env["ASTRA_TOKEN_FILE"] = str(tokens / "viewer.token")

            history = json.loads(drift("log", tip, "-n", "2", "--json"))
            self.assertEqual([row["parents"] for row in history], [[original], [base]])
            merge = ("merge", tip, "-b", "review", "--base", base)
            grants = ("--allow-path", VIDEO, "--allow-path", preview)
            denied = json.loads(drift(*merge, *grants, "--dry-run", status=3))
            self.assertEqual(denied["status"], "outside-scope")
            self.assertEqual(denied["conflicts"], ["renders", "renders/.astra-previews"])
            drift(*merge, *grants, status=3)
            self.assertEqual(drift("head", "review"), base)
            stage = (*merge, "--allow-path", "renders")
            self.assertEqual(json.loads(drift(*stage, "--dry-run"))["status"], "clean")
            candidate = drift(*stage)
            self.assertEqual(drift("head", "main"), base)
            self.assertEqual(drift("head", "review"), candidate)
            self.assertEqual(json.loads(drift("summary", candidate))["parents"], [base, tip])
            self.assertEqual(drift("diff", tip, candidate), "")
            expected = sorted(["renders", "renders/.astra-previews", VIDEO, preview])
            self.assertEqual(
                json.loads(drift("diff", base, candidate, "--json")),
                [{"op": "A", "path": path} for path in expected],
            )
            self.assertEqual(json.loads(drift("verify", candidate, "--history"))["commits"], 4)
            self.assertEqual(self.cli("get", VIDEO, "--ref", candidate), b"original")
            self.assertEqual(self.cli("get", preview, "--ref", candidate), b"viewing copy")
            approval = ("promote", candidate, "-b", "main", "--base", base)
            self.assertEqual(json.loads(drift(*approval, "--dry-run"))["status"], "clean")
            self.assertEqual(drift(*approval), candidate)
            drift(*approval, status=3)
            self.assertEqual(self.cli("head", "main").decode().strip(), candidate)


if __name__ == "__main__":
    unittest.main()
