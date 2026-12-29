"""Pinned reads without FUSE. Set DRIFT_BIN to include the native loopback gateway."""

from contextlib import closing
import errno
import hashlib
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "scripts"), str(ROOT / "tests")]
import astra_mount as live
import labs_monorepo
from bridges.cloud.origin import content_id

PIN = "1" * 64
OTHER = "2" * 64


def identity(*parts):
    return content_id({"chunks": [(hashlib.sha256(p).hexdigest(), len(p)) for p in parts]})


class Preload(unittest.TestCase):
    def connect(self, files, *, capability=True, ref=PIN, gateway=live.PreloadGateway):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        access = dict(branch=None, subtree=None, max_upload=1 << 20)
        if capability is not None:
            access["batch_small"] = capability
        entries = [dict(path=p, kind="file", size=len(data), content_id=identity(data))
                   for p, data in reversed(files.items())]
        directories = {str(d) for path in files for d in Path(path).parents if d.parts}
        entries.extend(dict(path=p, kind="dir") for p in directories)
        entries.append(dict(path="alias", kind="link", target=next(iter(files))))
        for entry in entries:
            entry.update(mode=0o755, mtime=1)

        api = gateway.session("http://127.0.0.1", "astra_v1_" + "0" * 64)
        api.conn = Mock(sock=None)
        self.requests = []
        self.change = None

        def respond():
            method, route, body, headers = api.conn.request.call_args.args
            self.requests.append((method, route))
            status, fields = 200, {}
            if (method, route) == ("GET", "/v1/access"):
                data = live.astra.encode(access)
            elif (method, route) == ("GET", "/v1/tree?ref=" + ref):
                data = live.astra.encode(dict(commit=PIN, entries=entries))
            else:
                self.assertEqual((method, route), ("POST", "/v1/small"))
                self.assertEqual(headers["Content-Type"], "application/json")
                self.assertEqual(headers["X-Astra-Report-Layout"], "1")
                self.assertLessEqual(len(body), 256 << 10)
                message = live.astra.decode(body)
                paths = self.paths = message["paths"]
                self.assertEqual(message, {"commit": PIN, "paths": sorted(set(paths))})
                self.assertTrue(1 <= len(paths) <= 2048)
                self.assertTrue(all(0 < len(files[p]) <= 16 << 10 for p in paths))
                data = b"".join(files[p] for p in paths)
                self.assertLessEqual(len(data), 1 << 20)
                fields = {"Content-Type": "application/octet-stream", "X-Astra-Commit": PIN}
                if self.change:
                    status, data, extra = self.change
                    fields.update(extra)
                if status == 200:
                    fields.setdefault("X-Astra-SHA256", hashlib.sha256(data).hexdigest())
            fields["Content-Length"] = str(len(data))
            return SimpleNamespace(status=status, getheader=fields.get, read=lambda *args: data)

        def read(pin, path, out, size, start, count):
            data = files[path] if pin == PIN else b"?" * size
            out.write(data[start:start + count])

        api.conn.getresponse.side_effect = respond
        api.read = Mock(side_effect=read)
        fs = live.FileSystem(api, ref, Path(tmp.name).resolve(), writable=False)
        self.addCleanup(fs.close)
        return fs

    def test_monorepo_one_post_instead_of_one_read_per_file(self):
        files = labs_monorepo.fixture()
        cold = self.connect(files, capability=None, gateway=live.astra.Gateway)
        for path, data in files.items():
            self.assertEqual(cold.read(cold.paths[path], 0, live.PAGE), data)
        self.assertEqual(cold.api.read.call_count, len(files))

        fs = self.connect(files)
        pages = fs.pages
        fs.api.preload(fs)
        fs.api.preload(fs)  # Never stack batches or double-count received bytes.
        ops = live.Operations(fs)
        self.addCleanup(ops.close)
        for path, data in files.items():
            fh = ops.open("/" + path, os.O_RDONLY)
            self.assertEqual(ops.read(None, 3, 1, fh), data[1:4])
            self.assertEqual(ops.read(None, live.PAGE, 0, fh), data)
            self.assertEqual(ops.read(None, 1, len(data), fh), b"")
            ops.release(None, fh)
        self.assertEqual(self.paths, sorted(files))
        self.assertEqual(self.requests, [("GET", "/v1/access"), ("GET", "/v1/tree?ref=" + PIN),
                                         ("POST", "/v1/small")])
        self.assertEqual(fs.status()["received"], sum(map(len, files.values())))
        fs.api.read.assert_not_called()
        self.assertEqual(pages.cache, {})
        with self.assertRaises(TypeError):
            fs.pages.files[".gitignore"] = b"changed"

    @unittest.skipUnless(os.getenv("DRIFT_BIN"), "requires native DRIFT_BIN")
    def test_native_gateway_preload_survives_branch_movement(self):
        from test_gateway_small import SmallGateway

        binary = Path(os.environ["DRIFT_BIN"]).resolve(strict=True)
        lab = SmallGateway()
        self.addCleanup(lab.doCleanups)
        lab.setUp()
        source = lab.root / "source"
        files = {"work/" + name: data for name, data in labs_monorepo.fixture().items()}
        for name, data in files.items():
            path = source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        (source / "work/link").symlink_to(".gitignore")
        large = bytes(16384) + b"!"
        (source / "work/large").write_bytes(large)

        def publish(base):
            return labs_monorepo.run(labs_monorepo.environment(lab.root), binary, "--store",
                                     lab.root / "store", "push", source, "--base", base).strip()

        def reader(pin, folder):
            url = f"http://127.0.0.1:{lab.server.server_port}"
            api = live.PreloadGateway(url, lab.root / "tokens/viewer.token")
            return closing(live.FileSystem(api, pin, lab.root / folder, writable=False))

        pin = publish(lab.base.id)
        with lab.serve(enabled=False), reader(pin, "disabled") as fs:
            with self.assertRaisesRegex(live.astra.Error, "batch-small"):
                fs.api.preload(fs)
            self.assertNotIn("small_batches", fs.api.json("meter"))

        with lab.serve(enabled=True), reader(pin, "old") as fs:
            # Move main between tree discovery and POST. Neither the batch nor
            # a subsequent ordinary range may resolve against the new head.
            (source / "work/.gitignore").write_bytes(b"obj/\n")
            (source / "work/large").unlink()
            changed = publish(pin)
            self.assertEqual(fs.api.head("main"), changed)
            pages = fs.pages
            fs.api.preload(fs)
            total = sum(map(len, files.values()))
            meter = fs.api.json("meter")
            self.assertEqual((meter["small_batches"], meter["small_files"], meter["file_bytes"]),
                             (1, len(files), total))
            self.assertEqual(meter["ranges"], 0)
            self.assertEqual(fs.status()["received"], total)
            self.assertEqual(fs.readlink(fs.paths["work/link"]), ".gitignore")
            for name, data in files.items():
                self.assertEqual(fs.read(fs.paths[name], 0, live.PAGE), data)
                self.assertEqual(fs.read(fs.paths[name], 1, 2), data[1:3])
            self.assertEqual(pages.cache, {})
            self.assertEqual(fs.api.json("meter"), meter)
            for _ in range(2):
                self.assertEqual(fs.read(fs.paths["work/large"], 16384, 1), b"!")
            meter = fs.api.json("meter")
            self.assertEqual((meter["ranges"], meter["file_bytes"]), (1, total + len(large)))
            self.assertEqual(fs.status()["received"], meter["file_bytes"])
            with reader(changed, "new") as peer:
                peer.api.preload(peer)
                self.assertEqual(peer.read(peer.paths["work/.gitignore"], 0, 5), b"obj/\n")
                self.assertEqual(fs.read(fs.paths["work/.gitignore"], 0, 5), b"out/\n")
                self.assertEqual(peer.api.json("meter")["small_batches"], 2)

    @unittest.skipUnless(os.getenv("DRIFT_BIN"), "requires native DRIFT_BIN")
    def test_native_preload_layout_refusal_keeps_pinned_reads_intact(self):
        from reference.driftfs.layout import Packer
        from test_gateway_small import SmallGateway, file

        lab = SmallGateway()
        self.addCleanup(lab.doCleanups)
        lab.setUp()
        pack = Packer({}, lab.repo.io.put)
        locs = []
        for i in range(65):
            locs.append(pack.add(bytes([i])))
            pack.flush()  # One verified byte per pack.
        rows = {f"p{i:02}": file(loc) for i, loc in enumerate(locs)}
        wide = lab.publish(rows)
        del rows["p64"]
        limit = lab.repo.publish("main", wide, lab.base.entries | rows, {}).id
        split = lab.repo.publish("main", limit, lab.base.entries | {
            "a": file(locs[0]), "b": file(locs[1], locs[2]),
        }, {}).id

        with lab.serve():
            def reader(pin):
                url = f"http://127.0.0.1:{lab.server.server_port}"
                api = live.PreloadGateway(url, lab.root / "tokens/viewer.token")
                return closing(live.FileSystem(api, pin, lab.root / pin, writable=False))

            with reader(lab.base.id) as fs:
                fs.api.preload(fs)
                self.assertEqual(fs.api.json("meter")["small_batches"], 0)
            with reader(limit) as fs:
                fs.api.preload(fs)
                self.assertEqual(fs.api.json("meter")["small_files"], 64)
                self.assertEqual(fs.read(fs.paths["p63"], 0, 1), bytes([63]))

            # The tree exposes sizes but omits locator counts and storage gaps.
            # Check the entire refusal before trying ordinary pinned reads.
            for pin, path, data in [
                (wide, "p64", bytes([64])),
                (split, "b", bytes([1, 2])),
            ]:
                with self.subTest(path=path), reader(pin) as fs:
                    pages, before = fs.pages, fs.api.json("meter")
                    with (
                        lab.server.origin.view(pin) as view,
                        patch.object(view.reader, "read_small") as native,
                        patch.object(view, "_lock") as pipe,
                    ):
                        fs.api.preload(fs)
                        # A cold read can hold this lock for the entire client deadline.
                        pipe.__enter__.assert_not_called()
                        native.assert_not_called()
                        with patch.object(view, "_closed", True), self.assertRaises(OSError) as closed:
                            view.read_small(sorted(fs.entries), report_layout=True)
                        self.assertEqual(closed.exception.errno, errno.EBADF)
                    self.assertIs(fs.pages, pages)
                    self.assertEqual(fs.status()["received"], 0)
                    self.assertEqual(fs.api.json("meter"), before)
                    self.assertEqual(fs.read(fs.paths[path], 0, live.PAGE), data)
                    self.assertEqual(fs.api.json("meter")["ranges"], before["ranges"] + 1)

    def test_only_exact_pin_and_eligible_files_bypass_pages(self):
        files = {"one": b"012345", "empty": b"", "big": bytes(16385), "._ignored": b"omit"}
        fs = self.connect(files)
        fs.api.preload(fs)
        self.assertEqual(self.paths, ["one"])
        for size, start, end in [(6, -1, 2), (6, 4, 2), (6, 5, 7), (5, 0, 1)]:
            with self.assertRaises(OSError):
                fs.pages.part(PIN, "one", size, start, end)
        self.assertEqual(fs.read(fs.paths["empty"], 0, 3), b"")
        self.assertEqual(fs.pages.part(OTHER, "one", 6, 1, 4), b"???")
        self.assertEqual(fs.read(fs.paths["one"], 1, 3), b"123")
        for _ in range(2):
            self.assertEqual(fs.read(fs.paths["big"], 16384, 10), b"\0")
        self.assertEqual(fs.api.read.call_count, 2)
        self.assertEqual(fs.status()["received"], 6 + 6 + 16385)
        empty = self.connect({"empty": b"", "big": bytes(16385)})
        empty.api.preload(empty)
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(empty.status()["received"], 0)

    def test_first_limit_stops_the_sorted_prefix(self):
        for count, suffix, size in ((2049, "", 1), (65, "", 16384), (400, 'é' * 120, 2)):
            with self.subTest(count=count):
                files = {f"{i:04}{suffix}": bytes(size) for i in range(count)}
                fs = self.connect(files)
                fs.api.preload(fs)
                n = len(self.paths)
                self.assertEqual(self.paths, sorted(files)[:n])
                self.assertLess(n, count)
                too_many = live.astra.encode({"commit": PIN, "paths": sorted(files)[:n + 1]})
                self.assertTrue(n == 2048 or n * size == 1 << 20 or len(too_many) > 256 << 10)
                miss = sorted(files)[n]
                self.assertEqual(fs.read(fs.paths[miss], 0, size), files[miss])
                fs.api.read.assert_called_once()
                self.assertEqual(fs.status()["received"], (n + 1) * size)

    def test_decline_only_an_explicit_layout_refusal_for_this_request(self):
        fs = self.connect({"a": b"x"})
        pages = fs.pages
        request = live.astra.encode({"commit": PIN, "paths": ["a"]})
        body = live.astra.encode({"error": "unsupported_small_layout"})
        headers = {"Content-Type": "application/json",
                   "X-Astra-Request-SHA256": hashlib.sha256(request).hexdigest()}
        for change in [
            (400, body, headers), (502, body, headers), (422, b"{}", headers),
            (422, body, {"Content-Type": "application/json"}),
            (422, body, headers | {"Content-Type": "text/plain"}),
            (422, body, headers | {"X-Astra-Commit": OTHER}),
            (422, body, headers | {"X-Astra-Request-SHA256": "0" * 64}),
            (422, body, headers | {"X-Astra-SHA256": hashlib.sha256(body).hexdigest()}),
            (422, body, headers | {"Transfer-Encoding": "chunked"}),
        ]:
            self.change = change
            with self.subTest(change=change), self.assertRaises(live.astra.Error):
                fs.api.preload(fs)
            self.assertIs(fs.pages, pages)
        self.change = 422, body, headers
        fs.api.preload(fs)
        self.assertIs(fs.pages, pages)
        self.assertEqual(fs.read(fs.paths["a"], 0, 1), b"x")
        fs.api.read.assert_called_once()

    def test_reject_entire_batch_even_if_first_item_verified(self):
        fs = self.connect({"a": b"ab", "b": b"cd"})
        pages = fs.pages
        for change in [(201, b"abcd", {}), (403, b"", {}), (200, b"abc", {}),
                       (200, b"abcde", {}), (200, b"abcd", {"Content-Type": "text/plain"}),
                       (200, b"abcd", {"X-Astra-Commit": OTHER}),
                       (200, b"abcd", {"X-Astra-SHA256": "0" * 64}),
                       (200, b"cdab", {}), (200, b"abXY", {})]:
            with self.subTest(change=change), self.assertRaises(live.astra.Error):
                self.change = change
                fs.api.preload(fs)
            self.assertIs(fs.pages, pages)
        self.change = None
        fs.entries["b"]["content_id"] = identity(b"c", b"d")
        with self.assertRaisesRegex(live.astra.Error, "content mismatch"):
            fs.api.preload(fs)
        self.assertIs(fs.pages, pages)
        self.assertEqual(fs.status()["received"], 0)
        self.assertEqual(pages.cache, {})

    def test_require_explicit_capability_and_immutable_commit(self):
        for flag in (None, False, 1, "true"):
            fs = self.connect({"a": b"x"}, capability=flag)
            with self.assertRaisesRegex(live.astra.Error, "batch-small"):
                fs.api.preload(fs)
            self.assertEqual(len(self.requests), 2)
        fs = self.connect({"a": b"x"}, ref="main")
        with self.assertRaises(live.astra.Error):
            fs.api.preload(fs)
        self.assertEqual(len(self.requests), 2)

    def test_inconsistent_tree_fails_before_batch_request(self):
        for files, ref in [({"a": b"x"}, OTHER), ({"../file": b"x"}, PIN),
                           ({"café": b"x", "cafe\u0301": b"y"}, PIN)]:
            with self.assertRaises(live.astra.Error):
                self.connect(files, ref=ref)
            self.assertEqual(len(self.requests), 2)

    def test_cli_requires_full_pin_and_read_only(self):
        with patch.object(live, "run", return_value=0) as run, patch("sys.stderr"):
            for flags in ([], ["--read-only"], ["--pin", PIN], ["--read-only", "--pin", "main"],
                          ["--read-only", "--pin", "A" * 64], ["--read-only", "--pin", PIN[:-1]]):
                with self.assertRaises(SystemExit):
                    live.main(["unused", "--preload-small", *flags])
            run.assert_not_called()
            for args in ([], ["--preload-small"]):
                self.assertEqual(live.main(["unused", "--read-only", "--pin", PIN, *args]), 0)
                self.assertEqual(run.call_args.args[0].preload_small, bool(args))


if __name__ == "__main__":
    unittest.main()
