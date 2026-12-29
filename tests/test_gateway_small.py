"""Opt-in native small-file reads. Run with DRIFT_BIN=/path/to/drift."""

import contextlib
import hashlib
import http.client
import io
import json
import os
from pathlib import Path
import signal
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from bridges import mount
from reference.driftfs.layout import Packer
from reference.driftfs.repo import Repo
from scripts import astra_auth, astra_gateway


def file(*chunks):
    return dict(kind="file", mode=0o600, mtime=0, size=sum(c[1] for c in chunks), chunks=list(chunks))


@unittest.skipUnless(os.getenv("DRIFT_BIN"), "requires native DRIFT_BIN")
class SmallGateway(unittest.TestCase):
    def setUp(self):
        binary = Path(os.environ["DRIFT_BIN"]).resolve(strict=True)
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.root = root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        env = dict(HOME=str(root), TMPDIR=str(root), PATH=os.defpath)
        stack.enter_context(patch.dict(os.environ, env, clear=True))
        self.args = ["--store", str(root / "store"), "--state", str(root / "state"),
                     "--auth-file", str(root / "auth"), "--port", "0"]
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(astra_auth.main(["init", "--auth-file", str(root / "auth"),
                                              "--output-dir", str(root / "tokens")]), 0)
        self.repo = Repo(root / "store", workers=1)
        empty = root / "empty"
        empty.mkdir()
        self.base = self.repo.push("main", empty)
        self.native = ["--bin", str(binary)]

    @contextlib.contextmanager
    def serve(self, enabled=True):
        flags = ["--batch-small"] if enabled else []
        opts = astra_gateway.options(self.args + self.native + flags)
        with astra_gateway.serve(opts) as self.server:
            thread = threading.Thread(target=self.server.serve_forever, args=(0.02,))
            thread.start()
            try:
                yield
            finally:
                self.server.shutdown()
                thread.join(5)

    def request(self, body=None, *, route="/v1/small", status=200, actor="viewer", report_layout=False):
        headers = {"Content-Type": "application/json"}
        if report_layout:
            headers["X-Astra-Report-Layout"] = "1"
        if actor:
            token = (self.root / f"tokens/{actor}.token").read_text().strip()
            headers["Authorization"] = "Bearer " + token
        if isinstance(body, dict):
            body = json.dumps(body).encode()
        with contextlib.closing(http.client.HTTPConnection(*self.server.server_address, timeout=10)) as conn:
            conn.request("GET" if body is None else "POST", route, body, headers)
            reply = conn.getresponse()
            data = reply.read()
        self.assertEqual(reply.status, status)
        if status != 200:
            self.assertEqual(reply.headers["Content-Type"], "application/json")
            self.assertIsNone(reply.headers.get("X-Astra-SHA256"))
            self.assertEqual(set(json.loads(data)), {"error"})
        return reply.headers, data

    def get(self, route):
        return json.loads(self.request(route=route)[1])

    def publish(self, rows):
        return self.repo.publish("main", self.base.id, self.base.entries | rows, {}).id

    def test_default_wire_and_disabled_endpoint(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            astra_gateway.options(self.args + ["--reference", "--batch-small"])
        with self.serve(enabled=False):
            self.assertNotIn("batch_small", self.get("/v1/access"))
            self.assertNotIn("small_batches", self.get("/v1/meter"))
            self.request(dict(commit=self.base.id, paths=["x"]), status=404)
            with self.server.origin.view(self.base.id) as view:
                self.assertNotIn("--batch-small", view.reader.process.args)
                with self.assertRaises(ValueError):
                    view.read_small(["x"])

    def test_pinned_order_headers_and_meter(self):
        pack = Packer({}, self.repo.io.put)
        a, b = file(pack.add(b"a\0b")), file(pack.add(b"yz"))
        pack.flush()
        pin = self.publish({"a": a, "same": a, "b space": b})
        self.repo.publish("main", pin, self.base.entries, {})
        request = dict(commit=pin, paths=["b space", "same", "a"])
        with self.serve():
            self.assertIs(self.get("/v1/access")["batch_small"], True)
            self.request(request, actor=None, status=401)
            self.request(request, route="/v1/small?ref=main", status=404)
            self.request(status=404)
            headers, data = self.request(request)
            self.assertEqual(data, b"yza\0ba\0b")
            self.assertEqual(headers["Content-Type"], "application/octet-stream")
            self.assertEqual(headers["X-Astra-Commit"], pin)
            self.assertEqual(headers["X-Astra-SHA256"], hashlib.sha256(data).hexdigest())
            self.assertEqual(int(headers["Content-Length"]), len(data))
            rows = self.get(f"/v1/tree?ref={pin}")["entries"]
            index = {row["path"]: row for row in rows}
            pos = 0
            for name in request["paths"]:
                size = index[name]["size"]
                digest = hashlib.sha256(data[pos:pos + size]).digest()
                expected = hashlib.sha256(b"astra-content-v1\x00" + digest + size.to_bytes(8, "big"))
                self.assertEqual(expected.hexdigest(), index[name]["content_id"])
                pos += size
            self.assertEqual(pos, len(data))
            meter = self.get("/v1/meter")
            self.assertEqual((meter["small_batches"], meter["small_files"], meter["file_bytes"]),
                             (1, 3, len(data)))
            self.assertEqual(self.request(route=f"/v1/file?ref={pin}&path=a")[1], b"a\0b")

    def test_strict_shape_and_eligibility(self):
        pack = Packer({}, self.repo.io.put)
        a, b = pack.add(b"a"), pack.add(b"b")
        large, limit = pack.add(bytes(16385)), pack.add(bytes(16384))
        pack.flush()
        rows = dict(a=file(a), split=file(a, b), empty=file(), large=file(large), limit=file(limit),
                    dir=dict(kind="dir", mtime=0, mode=0o700),
                    link=dict(kind="link", mtime=0, mode=0o777, target="a"))
        pin = self.publish(rows)
        valid = dict(commit=pin, paths=["a"])
        with self.serve():
            for bad in [b"[]", b'{"commit":0,"commit":1}', {}, valid | {"extra": 0},
                        *[dict(valid, commit=value) for value in ("main", "A"*64, "0"*63, 0, None)],
                        *[dict(valid, paths=value) for value in
                          ("a", [], ["a", "a"], [None], [[]], [""], ["../a"], ["a//b"],
                           ["a/."], ["/a"], ["a\0b"], ["\ud800"], ["a", "split"], ["empty"])]]:
                self.request(bad, status=400)
            for absent in ["missing", "link", "dir"]:
                self.request(dict(valid, paths=["a", absent]), status=404)
            self.request(dict(valid, commit="0"*64), status=404)
            self.request(dict(valid, paths=["large"]), status=413)
            # A split file cannot turn any other input error into a layout refusal.
            for path, code in [("missing", 404), ("empty", 400), ("large", 413)]:
                self.request(dict(valid, paths=["split", path]), status=code, report_layout=True)
            self.request(dict(valid, paths=[str(i) for i in range(2049)]), status=413)
            raw = json.dumps(valid).encode().ljust(256 << 10)
            self.request(raw + b" ", status=413)
            self.assertEqual(self.get("/v1/meter")["small_batches"], 0)
            self.assertEqual(self.request(raw)[1], b"a")
            self.assertEqual(self.request(dict(valid, paths=["limit"]))[1], bytes(16384))

    def test_maximum_batch_partial_pipe_writes_and_refusal(self):
        pack = Packer({}, self.repo.io.put)
        # Punctuation inside a valid path is not a structural JSON delimiter.
        files = {f"f{i},,,,,,,,": i.to_bytes(2, "little") * 256 for i in range(2048)}
        rows = {name: file(pack.add(data)) for name, data in files.items()}
        rows["larger"] = file(pack.add(bytes(513)))
        pack.flush()
        pin = self.publish(rows)
        names = list(reversed(files))
        with self.serve(), self.server.origin.view(pin) as view:
            proc = view.reader.process
            fd = proc.stdin.fileno()
            write = os.write

            def short(dst, data):
                return write(dst, data[:257] if dst == fd else data)

            with patch.object(os, "write", short):
                _, data = self.request(dict(commit=pin, paths=names))
            self.assertTrue(data == b"".join(files[name] for name in names))
            self.request(dict(commit=pin, paths=names[:-1] + ["larger"]), status=413)
            # 65 disjoint ranges trigger a native zero response on a valid request.
            sparse = dict(commit=pin, paths=names[:130:2])
            self.request(sparse, status=502)
            self.assertIs(view.reader.process, proc)
            headers, body = self.request(sparse, report_layout=True, status=422)
            self.assertEqual(json.loads(body), {"error": "unsupported_small_layout"})
            self.assertEqual(headers["X-Astra-Commit"], pin)
            canonical = json.dumps(sparse, sort_keys=True, separators=(",", ":")).encode()
            self.assertEqual(headers["X-Astra-Request-SHA256"], hashlib.sha256(canonical).hexdigest())
            self.assertEqual(self.get("/v1/meter")["small_files"], 2048)
            # Joining two runs makes this larger request fit in 64 ranges.
            sparse["paths"].append(names[1])
            _, data = self.request(sparse, report_layout=True)
            self.assertEqual(data, b"".join(files[n] for n in sparse["paths"]))
            name = names[1]
            self.assertEqual(self.request(route=f"/v1/file?ref={pin}&path={name}")[1], files[name])

    def test_stalled_full_request_pipe_times_out_and_reopens_pinned(self):
        pack = Packer({}, self.repo.io.put)
        row = file(pack.add(b"old"))
        pack.flush()
        names = [f"f{i}" for i in range(2048)]
        pin = self.publish(dict.fromkeys(names, row))
        with self.serve(), self.server.origin.view(pin) as view:
            proc = view.reader.process
            fd = proc.stdin.fileno()
            self.assertFalse(os.get_blocking(fd))
            self.repo.publish("main", pin, self.base.entries, {})
            proc.send_signal(signal.SIGSTOP)
            try:
                # Darwin can grow pipes, so explicitly fill this one before
                # sending the 16 KiB of row IDs. No reply read should start.
                _, status = os.waitpid(proc.pid, os.WUNTRACED)
                self.assertTrue(os.WIFSTOPPED(status))
                with self.assertRaises(BlockingIOError):
                    for _ in range(1024):
                        os.write(fd, bytes(4096))
                view.reader.timeout = 0.1
                with patch.object(view.reader, "_receive", side_effect=AssertionError):
                    with self.assertRaises(OSError) as failure:
                        view.read_small(names)
                self.assertIsInstance(failure.exception.__cause__, TimeoutError)
                self.assertIsNone(view.reader.process)
                self.assertIsNotNone(proc.returncode)
            finally:
                if proc.poll() is None:
                    proc.kill()
            self.assertEqual(view.read_small(names), b"old" * len(names))
            self.assertEqual(view.reader.id, pin)

    def test_corrupt_late_file_and_bad_length_fail_closed(self):
        pack = Packer({}, self.repo.io.put)
        a, bad = pack.add(b"good"), pack.add(b"bad")
        pack.flush()
        bad[0] = hashlib.sha256(b"???").hexdigest()
        pin = self.publish({"a": file(a), "bad": file(bad)})
        with self.serve(), self.server.origin.view(pin) as view:
            self.request(dict(commit=pin, paths=["a", "bad"]), status=502)
            self.request(dict(commit=pin, paths=["a", "bad"]), status=502, report_layout=True)
            with patch.object(view.reader, "_receive", return_value=mount.LENGTH.pack(5)):
                self.request(dict(commit=pin, paths=["a"]), status=502, report_layout=True)
            self.assertIsNone(view.reader.process)
            self.assertEqual(self.get("/v1/meter")["file_bytes"], 0)
            self.assertEqual(self.request(dict(commit=pin, paths=["a"]))[1], b"good")
            self.assertIn("--batch-small", view.reader.process.args)


if __name__ == "__main__":
    unittest.main()
