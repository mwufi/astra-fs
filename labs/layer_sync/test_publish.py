"""Offline tests. Set DRIFT_TEST_MOTO=1 and ASTRA_LAYER_BIN for integration."""

from __future__ import annotations

import base64
import io
import logging
import os
import struct
import sys
import tempfile
import unittest
from contextlib import closing, contextmanager
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

if __package__:
    from . import apply, history, publish
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import apply
    import history
    import publish

BUCKET, PREFIX = "astra-layer-test", "scope/test"
REF = PREFIX + "/refs/layer"
EMPTY = (bytes(32), None)
FILES = {10: b"abcdefgh", 2: b"123456789"}
EDITS = [(10, 2, b"abcd"), (2, 8, b"!"), (10, 3, b"XY")]


def fingerprint(files):
    result = sha256(b"ABASE01\n")
    for ident, body in sorted(files.items()):
        result.update(struct.pack("<IQ", ident, len(body)))
        result.update(sha256(body).digest())
    return result.digest()


BASE = fingerprint(FILES)
SIZES = {i: len(body) for i, body in FILES.items()}


def pack(previous=EMPTY, sequence=1, edits=EDITS, base=BASE):
    return (
        b"APACK01\n"
        + base
        + previous[0]
        + struct.pack("<QQ", sequence, len(edits))
        + b"".join(struct.pack("<IIQ", i, len(data), off) + data for i, off, data in edits)
    )


def key(data):
    return PREFIX + "/layers/" + sha256(data).hexdigest()


class Error(Exception):
    def __init__(self, status, code="", delay="0"):
        super().__init__("private provider error")
        self.response = {
            "Error": {"Code": code or str(status)},
            "ResponseMetadata": {"HTTPStatusCode": status, "HTTPHeaders": {"retry-after": delay}},
        }


class Storage:
    """Record attempted requests independently from successful state changes."""

    def __init__(self):
        self.objects = {}
        self.calls = []
        self.writes = []
        self.before = {}
        self.after = {}
        self.receipt = False

    def get_object(self, *, Bucket, Key):
        assert Bucket == BUCKET
        self.calls.append(("GET", Key))
        if Key not in self.objects:
            raise Error(404, "NoSuchKey")
        data, tag = self.objects[Key]
        return {"Body": io.BytesIO(data), "ContentLength": len(data), "ETag": tag}

    def put_object(self, *, Bucket, Key, Body, **condition):
        assert Bucket == BUCKET and type(Body) is bytes
        self.calls.append(("PUT", Key, condition))
        if self.before.get(Key):
            raise self.before[Key].pop(0)
        if condition == {"IfNoneMatch": "*"}:
            if Key in self.objects:
                raise Error(412)
        elif (
            Key != REF or Key not in self.objects or condition != {"IfMatch": self.objects[Key][1]}
        ):
            raise Error(412)
        self.writes.append(Key)
        tag = f'"revision-{len(self.writes)}"'
        self.objects[Key] = Body, tag
        if self.after.get(Key):
            raise self.after[Key].pop(0)
        reply = {"ETag": tag}
        if self.receipt:
            reply["ChecksumSHA256"] = base64.b64encode(sha256(Body).digest()).decode()
        return reply


def mirror(client):
    return publish.Mirror(client, BUCKET, PREFIX, base=BASE, sizes=SIZES)


class TestMirror(unittest.TestCase):
    def setUp(self):
        self.client = Storage()
        self.m = mirror(self.client)
        sleep = patch.object(publish, "sleep")
        self.sleep = sleep.start()
        self.addCleanup(sleep.stop)

    def reject(self, writer, raw, previous):
        before = self.client.objects.copy()
        self.client.calls.clear()
        with self.assertRaises(ValueError):
            writer.publish(raw, previous)
        self.assertFalse(any(op[0] == "PUT" for op in self.client.calls))
        self.assertEqual(self.client.objects, before)

    def test_publish_requires_a_trusted_snapshot_of_the_base(self):
        bare = publish.Mirror(self.client, BUCKET, PREFIX)
        self.reject(bare, pack(), EMPTY)
        for base, sizes in ((BASE, None), (None, SIZES), (bytes(32), SIZES),
                            (BASE, {True: 1}), (BASE, {1: False}), (BASE, {2: 1 << 64})):
            with self.subTest(sizes=sizes), self.assertRaises(ValueError):
                publish.Mirror(self.client, BUCKET, PREFIX, base=base, sizes=sizes)
        sizes = SIZES.copy()
        writer = publish.Mirror(self.client, BUCKET, PREFIX, base=BASE, sizes=sizes)
        sizes.update({7: 1, 2: 10})
        self.reject(writer, pack(edits=[(7, 0, b"X")]), EMPTY)
        self.reject(writer, pack(edits=[(2, 9, b"X")]), EMPTY)
        self.assertEqual(self.client.calls, [])
        head = writer.publish(pack(), EMPTY)
        self.assertEqual(bare.load(), head)
        self.assertEqual(bare.fetch(head[0]), pack())

    def test_bad_candidates_fail_before_any_object_update(self):
        first = self.m.publish(pack(), EMPTY)
        for writer in (self.m, mirror(self.client)):
            for bad in ((7, 0, b"X"), (2, 9, b"X"), (10, 7, b"XY")):
                self.reject(writer, pack(first, 2, [*EDITS, bad]), first)
                self.assertEqual(self.client.calls, [])
            self.reject(writer, pack(first, 2, base=b"x" * 32), first)
            self.reject(writer, pack(first, 65537), first)
        self.assertEqual(history.pin(self.m, "valid", BASE, SIZES), first[0])

    def test_cold_parent_and_exact_retry_check_even_distant_bad_edits(self):
        for bad in (pack(edits=[(7, 0, b"x")]), pack(edits=[(2, 9, b"x")]),
                    pack(base=b"!" * 32)):
            first = sha256(bad).digest(), '"old"'
            second = pack(first, 2)
            head = sha256(second).digest(), '"new"'
            self.client.objects = {key(bad): (bad, "a"), key(second): (second, "b"), REF: head}
            cold = mirror(self.client)
            self.reject(cold, pack(head, 3), cold.load())
            self.assertEqual(self.client.calls, [("GET", key(second)), ("GET", key(bad))])
            self.reject(cold, second, first)

    def test_real_edit_ceiling_applies_across_warm_cold_and_retried_heads(self):
        edits = [(2, 0, b"A")] * 32768
        first = self.m.publish(pack(edits=edits), EMPTY)
        second = pack(first, 2, edits)
        head = self.m.publish(second, first)
        self.assertEqual(history.pin(self.m, "full", BASE, SIZES), head[0])
        retry = mirror(self.client)
        self.assertEqual(retry.publish(second, first), head)
        extra = pack(head, 3, [(2, 0, b"B")])
        for writer in (self.m, retry, mirror(self.client)):
            self.reject(writer, extra, writer.load())
        # Reproduce the two-object boundary independently of the three-object case.
        store = Storage()
        full = mirror(store).publish(pack(edits=edits * 2), EMPTY)
        cold = mirror(store)
        self.assertEqual(cold.load(), full)
        store.calls.clear()
        with self.assertRaises(ValueError):
            cold.publish(pack(full, 2, [(2, 0, b"B")]), full)
        self.assertEqual(store.calls, [("GET", key(pack(edits=edits * 2)))])
        self.assertEqual(store.objects[REF], full)

    def test_cached_prefix_counts_when_another_publisher_added_a_suffix(self):
        first = self.m.publish(pack(), EMPTY)
        other = mirror(self.client)
        second = pack(first, 2)
        head = other.publish(second, first)
        self.assertEqual(self.m.load(), head)
        with patch.object(apply, "MAX_EDITS", len(EDITS) * 3 - 1):
            self.reject(self.m, pack(head, 3), head)
            self.assertEqual(self.client.calls, [("GET", key(second))])
        self.m.publish(pack(head, 3), head)

    def test_portable_and_native_byte_limits_include_framing(self):
        first = pack()
        head = self.m.publish(first, EMPTY)
        second = pack(head, 2, [(2, 0, b"x")])
        wire = len(first) + len(second)
        wal = 40 + 2 * 96 + 4 * 48 + sum(len(e[2]) for e in EDITS) + 1
        for writer in (self.m, mirror(self.client)):
            writer.load()
            with patch.object(apply, "MAX_BYTES", wire - 1):
                self.reject(writer, second, head)
            with patch.object(publish, "MAX_WAL", wal - 1):
                self.reject(writer, second, head)
        with patch.object(apply, "MAX_BYTES", wire), patch.object(publish, "MAX_WAL", wal):
            tip = self.m.publish(second, head)
            self.assertEqual(history.pin(self.m, "boundary", BASE, SIZES), tip[0])

    def test_cold_chain_rejects_oversize_parent_before_body_read(self):
        raw = pack()
        first = self.m.publish(raw, EMPTY)
        cold = mirror(self.client)
        cold.load()
        second = pack(first, 2)
        body = io.BytesIO(raw)
        with (patch.object(apply, "MAX_BYTES", len(raw) + len(second) - 1),
              patch.object(body, "read", side_effect=AssertionError("body read")),
              patch.object(self.client, "get_object",
                           return_value={"ContentLength": len(raw), "Body": body})):
            self.reject(cold, second, first)
        self.assertTrue(body.closed)

    def test_wire_and_operation_cost(self):
        self.assertEqual(self.m.load(), EMPTY)
        first = pack()
        head = self.m.publish(first, EMPTY)
        self.assertEqual(head, (sha256(first).digest(), '"revision-2"'))
        self.assertEqual(self.client.objects[REF], head)
        second = pack(head, 2)
        new = self.m.publish(second, head)
        self.assertEqual(
            self.client.calls,
            [
                ("GET", REF),
                ("PUT", key(first), {"IfNoneMatch": "*"}),
                ("GET", key(first)),
                ("PUT", REF, {"IfNoneMatch": "*"}),
                ("PUT", key(second), {"IfNoneMatch": "*"}),
                ("GET", key(second)),
                ("PUT", REF, {"IfMatch": head[1]}),
            ],
        )
        cold = mirror(self.client)
        self.assertEqual(cold.load(), new)
        self.assertEqual(cold.fetch(new[0]), second)
        self.assertEqual(cold.fetch(head[0]), first)
        self.client.receipt = True
        self.client.calls.clear()
        self.m.publish(pack(new, 3), new)
        self.assertEqual([op[0] for op in self.client.calls], ["PUT", "PUT"])

    def test_stale_and_forged_parent_never_advance(self):
        first = self.m.publish(pack(), EMPTY)
        slow = mirror(self.client)
        self.assertEqual(slow.load(), first)
        winner = self.m.publish(pack(first, 2), first)
        other = pack(first, 2, [(2, 1, b"other")])
        with self.assertRaises(publish.Conflict):
            slow.publish(other, first)
        with self.assertRaises(publish.Conflict):
            slow.publish(other, (first[0], winner[1]))
        with self.assertRaises(publish.Conflict):
            slow.publish(other, winner)
        with self.assertRaises(publish.Conflict):
            mirror(self.client).publish(pack(edits=[(2, 0, b"x")]), EMPTY)
        self.assertEqual(self.client.objects[REF], winner)
        self.assertEqual(self.client.writes.count(REF), 2)

    def test_lost_replies_and_exact_retries(self):
        first = pack()
        self.client.after = {key(first): [TimeoutError()], REF: [Error(503)]}
        head = self.m.publish(first, EMPTY)
        self.assertEqual(head, self.client.objects[REF])
        self.assertEqual(self.m.publish(first, EMPTY), head)
        self.assertEqual(mirror(self.client).publish(first, EMPTY), head)
        second = pack(head, 2)
        self.client.after[REF] = [TimeoutError()]
        new = self.m.publish(second, head)
        self.assertEqual(mirror(self.client).publish(second, head), new)
        self.assertEqual(self.client.writes, [key(first), REF, key(second), REF])

    def test_timeout_before_commit_requires_unchanged_head(self):
        first = self.m.publish(pack(), EMPTY)
        self.client.calls.clear()
        self.client.before[REF] = [TimeoutError(), Error(409)]
        self.m.publish(pack(first, 2), first)
        cas = ("PUT", REF, {"IfMatch": first[1]})
        self.assertEqual(self.client.calls[-5:], [cas, ("GET", REF), cas, ("GET", REF), cas])
        self.assertEqual(self.client.writes.count(REF), 2)

    def test_lost_ack_and_unreadable_head_never_replay(self):
        self.client.receipt = True
        self.client.after[REF] = [TimeoutError()]
        with (
            patch.object(self.client, "get_object", side_effect=Error(403)),
            self.assertRaisesRegex(OSError, "HTTP 403"),
        ):
            self.m.publish(pack(), EMPTY)
        self.assertEqual(self.client.calls.count(("PUT", REF, {"IfNoneMatch": "*"})), 1)
        self.assertEqual(self.m.publish(pack(), EMPTY), self.m.load())
        self.assertEqual(self.client.writes.count(REF), 1)

    def test_timeout_with_competing_winner(self):
        first = self.m.publish(pack(), EMPTY)
        other = mirror(self.client)
        original = self.client.put_object

        def race(**kw):
            if kw["Key"] == REF:
                with patch.object(self.client, "put_object", original):
                    other.publish(pack(first, 2, [(2, 0, b"other")]), first)
                raise TimeoutError()
            return original(**kw)

        with patch.object(self.client, "put_object", race), self.assertRaises(publish.Conflict):
            self.m.publish(pack(first, 2), first)
        self.assertEqual(self.client.writes.count(REF), 2)
        self.assertEqual(self.m.fetch(self.m.load()[0]), pack(first, 2, [(2, 0, b"other")]))

    def test_retry_bound_throttle_and_terminal_error(self):
        self.client.before[REF] = [Error(429, delay="3"), Error(429)]
        head = self.m.publish(pack(), EMPTY)
        self.assertEqual([int(c.args[0]) for c in self.sleep.call_args_list], [3, 2])
        for failures, attempts in [
            ([Error(429)] * 4, 3),
            ([TimeoutError()] * 4, 3),
            ([Error(429, delay="90")], 1),
            ([Error(403, "NoSuchKey")], 1),
        ]:
            with self.subTest(attempts=attempts):
                self.client.calls.clear()
                self.client.before[REF] = failures
                with self.assertRaises(OSError) as err:
                    self.m.publish(pack(head, 2), head)
                self.assertNotIn("private", str(err.exception))
                self.assertEqual(
                    self.client.calls.count(("PUT", REF, {"IfMatch": head[1]})), attempts
                )
                self.assertEqual(self.client.objects[REF], head)

    def test_verify_before_publication(self):
        data = pack()
        self.client.objects[key(data)] = (data[:-1] + b"?", '"bad"')
        with self.assertRaises(ValueError):
            self.m.publish(data, EMPTY)
        del self.client.objects[key(data)]
        with (
            patch.object(self.client, "put_object", return_value={"ChecksumSHA256": "wrong"}),
            self.assertRaises(ValueError),
        ):
            self.m.publish(data, EMPTY)
        self.client.before[key(data)] = [Error(500)] * 3
        with self.assertRaises(OSError):
            self.m.publish(data, EMPTY)
        self.assertNotIn(REF, self.client.objects)
        self.assertFalse(any(op[:2] == ("PUT", REF) for op in self.client.calls))

    def test_successful_put_still_requires_verification(self):
        original = self.client.put_object

        def damage(**kw):
            result = original(**kw)
            stored, tag = self.client.objects[kw["Key"]]
            self.client.objects[kw["Key"]] = stored[:-1], tag
            return result

        with patch.object(self.client, "put_object", damage), self.assertRaises(ValueError):
            self.m.publish(pack(), EMPTY)
        self.assertEqual(self.client.writes, [key(pack())])

    def test_damaged_history_rejected_by_cold_publisher(self):
        first = self.m.publish(pack(), EMPTY)
        second = self.m.publish(pack(first, 2), first)
        for bad in [pack(second, 4), pack(second, 3, base=bytes(32))]:
            with self.assertRaises(ValueError):
                mirror(self.client).publish(bad, second)
        self.client.objects[key(pack())] = (b"damaged", '"wrong"')
        with self.assertRaises(ValueError):
            mirror(self.client).publish(pack(second, 3), second)
        del self.client.objects[key(pack())]
        with self.assertRaises(FileNotFoundError):
            mirror(self.client).publish(pack(second, 3), second)
        self.assertEqual(len(self.client.writes), 4)

    def test_invalid_edits_and_limits(self):
        data = pack()
        for bad in [
            b"",
            bytearray(data),
            b"?" + data[1:],
            data[:88],
            data[:-1],
            data + b"x",
            pack(sequence=0),
            pack(sequence=2),
            pack((b"x" * 32, None)),
            pack(edits=[]),
            pack(edits=[(0, 0, b"a")]),
            pack(edits=[(1_000_001, 0, b"a")]),
            pack(edits=[(1, 0, b"")]),
            pack(edits=[(1, 0, bytes((4 << 20) + 1))]),
            pack(edits=[(1, (1 << 64) - 1, b"a")]),
            pack(edits=[(1, 0, b"a")] * 65537),
        ]:
            with self.subTest(size=len(bad)), self.assertRaises(ValueError):
                self.m.publish(bad, EMPTY)
        self.assertEqual(self.client.calls, [])
        files = {1: b"x", 1_000_000: bytes(4 << 20)}
        base = fingerprint(files)
        sizes = {i: len(body) for i, body in files.items()}
        for edits in [[(1, 0, b"a")] * 65536, [(1_000_000, 0, files[1_000_000])]]:
            writer = publish.Mirror(Storage(), BUCKET, PREFIX, base=base, sizes=sizes)
            writer.publish(pack(edits=edits, base=base), EMPTY)

    def test_invalid_remote_lengths_etags_and_errors(self):
        for value, tag in [
            (b"x", '"a"'),
            (bytes(32), '"a"'),
            (bytes(33), '"a"'),
            *[(b"a" * 32, bad) for bad in [None, "*", "W/a", "a,b", "a\nb", '"']],
        ]:
            self.client.objects[REF] = value, tag
            with self.assertRaises((OSError, ValueError)):
                self.m.load()
        for size, status in [(32, 200), (129 << 20, 200), (1, 206)]:
            body = io.BytesIO(b"x")
            reply = {
                "Body": body,
                "ContentLength": size,
                "ResponseMetadata": {"HTTPStatusCode": status},
            }
            with (
                patch.object(self.client, "get_object", return_value=reply),
                self.assertRaises(OSError),
            ):
                self.m.fetch(b"a" * 32)
            self.assertTrue(body.closed)
        for error in [Error(404, "NoSuchBucket"), Error(403, "NoSuchKey"), Error(500)]:
            with (
                patch.object(self.client, "get_object", side_effect=error),
                self.assertRaises(OSError),
            ):
                self.m.load()

    def test_scope_and_input_validation(self):
        for prefix in ["", "a/", "/a", "a//b", "a/../c", "a?b", "a" * 953]:
            with self.assertRaises(ValueError):
                publish.Mirror(self.client, BUCKET, prefix)
        self.client.meta = SimpleNamespace(
            config=SimpleNamespace(retries={"total_max_attempts": 3})
        )
        with self.assertRaises(ValueError):
            mirror(self.client)
        for prev in [None, (bytes(32),), (bytes(32), "*"), (b"x" * 32, None), (b"a", "tag")]:
            with self.assertRaises(ValueError):
                self.m.publish(pack(), prev)
        for digest in [bytearray(32), b"a", bytes(32)]:
            with self.assertRaises(ValueError):
                self.m.fetch(digest)
        self.assertEqual(self.client.calls, [])


@contextmanager
def loopback():
    with (
        tempfile.TemporaryDirectory() as tmp,
        patch.dict(
            os.environ,
            clear=True,
            HOME=tmp,
            AWS_ACCESS_KEY_ID="synthetic",
            AWS_SECRET_ACCESS_KEY="synthetic",
            AWS_CONFIG_FILE=os.devnull,
            AWS_SHARED_CREDENTIALS_FILE=os.devnull,
            BOTO_CONFIG=os.devnull,
            AWS_EC2_METADATA_DISABLED="true",
            AWS_DEFAULT_REGION="us-east-1",
            NO_PROXY="127.0.0.1",
        ),
    ):
        import boto3
        from botocore.config import Config
        from moto.server import ThreadedMotoServer

        server = ThreadedMotoServer(ip_address="127.0.0.1", port=0, verbose=False)
        server.start()
        try:
            host, port = server.get_host_and_port()
            if host != "127.0.0.1":
                raise RuntimeError("expected local Moto")
            config = Config(
                signature_version="s3v4",
                s3={"addressing_style": "path"},
                proxies={},
                retries={"total_max_attempts": 1},
                request_checksum_calculation="when_required",
                response_checksum_validation="when_required",
            )
            with (
                patch.object(logging.getLogger("werkzeug"), "disabled", True),
                closing(
                    boto3.Session().client(
                        "s3", endpoint_url=f"http://{host}:{port}", config=config
                    )
                ) as client,
            ):

                def guard(request, **_):
                    if not request.url.startswith(f"http://{host}:{port}/"):
                        raise RuntimeError("unexpected SDK destination")

                client.meta.events.register("before-send.s3", guard)
                client.create_bucket(Bucket=BUCKET)
                yield client
        finally:
            server.stop()


class TestInterop(unittest.TestCase):
    @unittest.skipUnless(os.getenv("DRIFT_TEST_MOTO") == "1", "enable loopback Moto")
    def test_boto3_conditional_wire(self):
        with loopback() as client:
            calls = []

            def record(request, **_):
                if request.method == "PUT":
                    self.assertGreater(int(request.headers["Content-Length"]), 0)
                    self.assertNotIn("Transfer-Encoding", request.headers)
                calls.append(
                    (
                        request.method,
                        request.headers.get("If-None-Match"),
                        request.headers.get("If-Match"),
                    )
                )

            client.meta.events.register("before-send.s3", record)
            a, b = mirror(client), mirror(client)
            first = a.publish(pack(), a.load())
            self.assertEqual(b.load(), first)
            data = pack(first, 2)
            second = a.publish(data, first)
            self.assertEqual(
                [x for x in calls if x[0] == "PUT"],
                [
                    ("PUT", b"*", None),
                    ("PUT", b"*", None),
                    ("PUT", b"*", None),
                    ("PUT", None, first[1].encode()),
                ],
            )
            with self.assertRaises(publish.Conflict):
                b.publish(pack(first, 2, [(2, 1, b"other")]), first)
            self.assertEqual(b.load(), second)
            self.assertEqual(b.fetch(second[0]), data)
            self.assertEqual(b.publish(data, first), second)
            client.put_object(Bucket=BUCKET, Key=key(data), Body=data[:-1])
            with self.assertRaises(ValueError):
                b.fetch(second[0])

            calls.clear()
            fast = publish.Mirror(client, BUCKET, "scope/receipt", base=BASE, sizes=SIZES,
                                  request_sha256=True)
            head = fast.publish(pack(), EMPTY)
            self.assertEqual([method for method, *_ in calls], ["PUT", "PUT"])
            self.assertEqual(fast.fetch(head[0]), pack())

            from botocore.exceptions import ReadTimeoutError

            def lose_reply(http_response, **_):
                if http_response.status_code == 200:
                    raise ReadTimeoutError(endpoint_url="http://127.0.0.1")

            client.meta.events.register("after-call.s3.PutObject", lose_reply)
            calls.clear()
            lost = publish.Mirror(client, BUCKET, "scope/lost", base=BASE, sizes=SIZES)
            head = lost.publish(pack(), EMPTY)
            self.assertEqual([method for method, *_ in calls], ["PUT", "GET", "PUT", "GET"])
            self.assertEqual(lost.load(), head)

    @unittest.skipUnless(os.getenv("ASTRA_LAYER_BIN"), "supply pinned native layer binary")
    def test_native_ordered_replay_on_distinct_base(self):
        with patch.object(
            sys,
            "path",
            [
                os.getenv(
                    "ASTRA_LAYER_CLIENT", str(Path(__file__).resolve().parents[2] / "scripts")
                ),
                *sys.path,
            ],
        ):
            from layer_client import Layer

        def replay(layer, data, base):
            # Independent decoding at the receiver. Preflight every range first.
            if data[8:40] != fingerprint({int(p.name): p.read_bytes() for p in base.iterdir()}):
                raise ValueError("wrong base")
            checked = []
            pos = 88
            for _ in range(int.from_bytes(data[80:88], "little")):
                ident, length, offset = struct.unpack_from("<IIQ", data, pos)
                pos += 16
                if ident not in FILES or offset + length > layer.size(ident):
                    raise ValueError("edit outside base")
                checked.append((ident, offset, data[pos : pos + length]))
                pos += length
            for edit in checked:
                layer.write(*edit)
            layer.sync()

        binary = os.environ["ASTRA_LAYER_BIN"]
        client = Storage()
        with tempfile.TemporaryDirectory() as tmp:
            a, b = (Path(tmp) / name for name in ("a", "b"))
            for root in [a, b]:
                (root / "base").mkdir(parents=True, mode=0o700)
                for ident, body in FILES.items():
                    (root / "base" / str(ident)).write_bytes(body)
            with Layer(binary, a) as writer:
                for edit in EDITS:
                    writer.write(*edit)
                writer.sync()
                expected = {i: writer.read(i, 0, len(body)) for i, body in FILES.items()}
            head = mirror(client).publish(pack(), EMPTY)
            with Layer(binary, b) as reader:
                with self.assertRaises(ValueError):
                    replay(reader, pack(edits=[*EDITS, (2, 9, b"x")]), b / "base")
                with self.assertRaises(ValueError):
                    replay(reader, pack(base=bytes(32)), b / "base")
                for i, body in FILES.items():
                    self.assertEqual(reader.read(i, 0, len(body)), body)
                replay(reader, mirror(client).fetch(head[0]), b / "base")
            self.assertNotEqual((a / "layer.wal").read_bytes(), (b / "layer.wal").read_bytes())
            with Layer(binary, b, readonly=True) as cold:
                for i, body in expected.items():
                    self.assertEqual(cold.read(i, 0, len(body)), body)
                    self.assertEqual((b / "base" / str(i)).read_bytes(), FILES[i])


if __name__ == "__main__":
    unittest.main()
