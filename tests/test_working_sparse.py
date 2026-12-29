"""Opt in with DRIFT_BIN to exercise late Mac drive reads without a mount."""

import contextlib
import hashlib
import os
import random
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "mac/Drive"), str(ROOT / "tests")]

import astra
import test_astra_gateway as gateway
from filesystem import FileSystem
from reference.driftfs.layout import FRAME, Packer


@unittest.skipUnless(os.getenv("DRIFT_BIN"), "set DRIFT_BIN to the native executable")
class WorkingSparse(unittest.TestCase):
    def test_late_random_reads_through_native_gateway(self):
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("DRIFT_CACHE", None)
        lab = gateway.GatewayTest()
        self.addCleanup(lab.doCleanups)
        lab.setUp()
        origin = lab.server.origin
        origin.engine.stream_reads = True

        # An odd period makes both signed and unsigned 32-bit wrap observable.
        # The logical clip crosses 4 GiB, but only one pack is stored.
        tile = hashlib.shake_256(b"late seeks").digest((3 << 20) + 37)
        repeats = (1 << 32) // len(tile) + 2
        size = repeats * len(tile)
        packer = Packer({}, origin.repo.io.put)
        loc = packer.add(tile)
        packer.flush()
        rows = origin.repo.snapshot(lab.base).entries.copy()
        rows["clip.mov"] = dict(
            kind="file", mode=0o644, mtime=1, size=size, chunks=[loc] * repeats
        )
        pin = origin.repo.publish("main", lab.base, rows, {}).id

        # Start above 4 GiB with a cold cache, then probe possible aliases.
        probe = 2 * FRAME + 53
        requests = [
            ((1 << 32) + probe, 4096),
            ((1 << 31) + probe, 4096),
            (probe, 4096),
            ((1 << 32) + probe, 4096),
            ((1 << 31) - 73, 257),
            ((1 << 32) - 71, 257),
            (size - len(tile) - 37, 8192),  # short final frame into the next chunk
            (size - 119, 4096), (size, 1), (size + 1, 1),
        ]
        rng = random.Random(471)
        for _ in range(24):
            requests.append((rng.randrange(1 << 31, size), rng.choice((1, 4096, FRAME))))
        doubled = tile + tile
        url = f"http://127.0.0.1:{lab.server.server_port}"
        drive = lab.root.resolve() / "drive"
        with (
            origin.view(pin) as view,
            patch.object(view.reader, "read", wraps=view.reader.read) as native,
            contextlib.closing(astra.Gateway(url, lab.tokens / "agent.token")) as api,
            contextlib.closing(FileSystem(api, pin, drive, writable=False)) as fs,
        ):
            ino = fs.lookup(1, "clip.mov")
            for offset, count in requests:
                with self.subTest(offset=offset, count=count):
                    data, attrs = fs.read_with_attrs(ino, offset, count)
                    self.assertEqual(attrs["size"], size)
                    start = offset % len(tile)
                    length = max(0, min(count, size - offset))
                    self.assertEqual(data, doubled[start:start + length])

            self.assertTrue(any(call.args[1] > (1 << 32) for call in native.call_args_list))
            meter = api.json("meter")
            self.assertGreater(meter["ranges"], 0)
            self.assertEqual(meter["whole_files"], 0)
            self.assertEqual(meter["upload_bytes"], 0)
            self.assertEqual(meter["file_bytes"], fs.pages.received)
            self.assertLessEqual(meter["file_bytes"], len(requests) * 2 * FRAME)


if __name__ == "__main__":
    unittest.main(verbosity=2)
