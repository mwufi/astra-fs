"""DRIFT_TEST_MOTO=1 DRIFT_BIN=/path/to/drift python3 -IB tests/test_streaming_cost.py"""

import base64
import contextlib
import hashlib
import http.client
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "mac/Local")]
import local
import r2
from r2_meter import R2Meter
from bridges.mount import _Stream
from reference.driftfs.layout import FRAME, Packer

MIB = 1 << 20
BUCKET = "astra-stream-test"
PREFIX = "synthetic"


@unittest.skipUnless(os.getenv("DRIFT_TEST_MOTO") == "1" and os.getenv("DRIFT_BIN"),
                     "requires DRIFT_TEST_MOTO=1 and DRIFT_BIN")
class StreamingCost(unittest.TestCase):
    def test_consecutive_ranges(self):
        binary = Path(os.environ["DRIFT_BIN"]).resolve(strict=True)
        with contextlib.ExitStack() as stack:
            root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
            env = dict(HOME=str(root), TMPDIR=str(root), PATH=os.defpath,
                       AWS_EC2_METADATA_DISABLED="true", AWS_CONFIG_FILE=os.devnull,
                       AWS_SHARED_CREDENTIALS_FILE=os.devnull, BOTO_CONFIG=os.devnull)
            stack.enter_context(patch.dict(os.environ, env, clear=True))
            import boto3
            from botocore.httpsession import URLLib3Session
            from moto import mock_aws

            stack.enter_context(patch.object(URLLib3Session, "send", side_effect=AssertionError("network")))
            stack.enter_context(mock_aws())
            client = stack.enter_context(contextlib.closing(boto3.client("s3", region_name="us-east-1")))
            client.create_bucket(Bucket=BUCKET)
            home = root / "profile"
            config = dict(bucket=BUCKET, prefix=PREFIX, initialize=True, endpoint="https://fixture.invalid")
            with (
                patch.object(local, "engine_options", return_value=["--bin", str(binary)]),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                uri = f"s3://{BUCKET}/{PREFIX}"
                server = stack.enter_context(r2.workspace(home, config, uri, threading.Event()))
            repo = server.origin.repo
            meter = R2Meter(PREFIX)
            meter.install(repo.io.store.client.meta.events)
            # Fix chunk boundaries so half-chunk reads and a short tail are repeatable.
            data = hashlib.shake_256(b"editable fixture").digest(5 * MIB + 2 * FRAME - 4096)
            packer = Packer({}, repo.io.put)
            chunks = [packer.add(data[:4 * MIB]), packer.add(data[4 * MIB:5 * MIB]),
                      packer.add(data[5 * MIB:])]
            packer.flush()
            base = repo.snapshot()
            entry = dict(kind="file", mode=0o600, mtime=0, size=len(data), chunks=chunks)
            pin = repo.publish("main", base.id, base.entries | {"clip.mp4": entry}, {}).id
            thread = threading.Thread(target=server.serve_forever, args=(0.02,))
            thread.start()
            stack.callback(thread.join, 5)
            stack.callback(server.shutdown)
            conn = stack.enter_context(contextlib.closing(http.client.HTTPConnection(
                *server.server_address, timeout=30)))
            token = (home / "access/agent.token").read_text().strip()
            headers = {"Authorization": "Bearer " + token}
            reads, pipes, packs = [], [], {}
            get, read = repo.io.store.get, _Stream.read

            def trace_get(key, offset=0, length=None):
                kind = key.split("/")[0]
                if kind == "packs":
                    kind = packs.setdefault(key, f"pack{len(packs)}")
                reads.append((kind, offset, length))
                return get(key, offset, length)

            def trace_pipe(reader, path, offset, length):
                pipes.append((offset, length))
                return read(reader, path, offset, length)

            stack.enter_context(patch.object(repo.io.store, "get", trace_get))
            stack.enter_context(patch.object(_Stream, "read", trace_pipe))

            def measure(label, ref, source, start, size, *, direct=False):
                reads.clear()
                pipes.clear()
                before = meter.snapshot()
                at = time.perf_counter()
                if direct:
                    # Same pin and SDK, one cold native request without the HTTP bridge.
                    with contextlib.closing(_Stream(server.origin.engine, ref, False, False, 30)) as s:
                        body = s.read("clip.mp4", start, size)
                        elapsed = time.perf_counter() - at
                else:
                    conn.request("GET", f"/v1/file?ref={ref}&path=clip.mp4",
                                 headers=dict(headers, Range=f"bytes={start}-{start + size - 1}"))
                    reply = conn.getresponse()
                    body = reply.read()
                    elapsed = time.perf_counter() - at
                    self.assertEqual(reply.status, 206)
                    self.assertEqual(reply.headers["X-Astra-SHA256"], hashlib.sha256(body).hexdigest())
                    self.assertEqual(reply.headers["X-Astra-Commit"], ref)
                ms = round(1000 * elapsed, 2)
                after = meter.snapshot()
                self.assertTrue(body == source[start:start + size], label)
                counts = {k: after[k] - before[k] for k in
                          ("metadata_requests", "metadata_bytes", "pack_requests", "pack_bytes")}
                ranges = [n for k, _, n in reads if k.startswith("pack")]
                self.assertEqual(counts["pack_bytes"], sum(ranges))
                self.assertEqual(counts["pack_requests"], len(ranges))
                self.assertEqual(after["range_requests"] - before["range_requests"], len(ranges))
                if __name__ == "__main__":
                    print(json.dumps(dict(label=label, ms=ms, reads=reads, pipes=pipes, **counts)))
                return counts

            # Playback requests four pages at a time during sustained small reads.
            block = 4 * FRAME
            first = measure("first", pin, data, 0, block)
            self.assertEqual((first["metadata_requests"], first["pack_requests"]), (2, 1))
            self.assertEqual(first["pack_bytes"], block)
            following = measure("next", pin, data, block, block)
            self.assertEqual((following["metadata_requests"], following["pack_requests"]), (0, 1))
            self.assertFalse(any(measure("repeat", pin, data, 0, block).values()))
            for i in range(2):
                half = measure(f"half-{i}", pin, data, 4 * MIB + i * block, block)
                self.assertEqual(half["pack_bytes"], block)
                self.assertLessEqual(half["pack_requests"], 2)
            head = measure("tail-first", pin, data, 5 * MIB, FRAME)
            tail = measure("tail-last", pin, data, 5 * MIB + FRAME, FRAME - 4096)
            # Currently the first request reads the full short chunk, and the
            # second fetches the last frame again. Allow cheaper plans.
            self.assertLessEqual(head["pack_bytes"] + tail["pack_bytes"],
                                 len(data) - 5 * MIB + (FRAME - 4096))

            start, edit = FRAME + 4096, b"x" * 4096
            updated = data[:start] + edit + data[start + len(edit):]
            part = dict(offset=start, data=base64.b64encode(edit).decode("ascii"))
            spec = dict(branch="main", path="clip.mp4", base=pin, message="Edit",
                        size=len(data), keep=len(data), parts=[part])
            conn.request("POST", "/v1/patch", json.dumps(spec),
                         headers=headers | {"Content-Type": "application/json"})
            reply = conn.getresponse()
            self.assertEqual(reply.status, 200)
            new = json.loads(reply.read())["commit"]
            edited = measure("edited", new, updated, 0, block)
            self.assertEqual(edited["pack_bytes"], block)
            # Keep the current cost as a ceiling. The control below joins adjacent
            # immutable ranges on each side of the edit in the same native reader.
            self.assertLessEqual(edited["pack_requests"], 5)
            following = measure("edited-next", new, updated, block, block)
            self.assertEqual((following["metadata_requests"], following["pack_requests"]), (0, 1))
            self.assertFalse(any(measure("original", pin, data, 0, block).values()))
            direct = measure("edited-native", new, updated, 0, block, direct=True)
            self.assertEqual(direct["pack_bytes"], block)
            self.assertLessEqual(direct["pack_requests"], 3)


if __name__ == "__main__":
    unittest.main()
