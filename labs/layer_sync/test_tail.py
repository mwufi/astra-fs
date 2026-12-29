"""Offline tail races, compatibility and deterministic request-cost simulation."""

import io
import os
from pathlib import Path
import sys
import unittest
from hashlib import sha256
from statistics import median
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from labs.layer_sync import apply, history, publish, tail
from labs.layer_sync.test_publish import (
    BASE, BUCKET, EDITS, EMPTY, FILES, PREFIX, REF, Error, Storage,
    fingerprint, key, loopback, mirror, pack,
)

HOT = f"{PREFIX}/{tail.KEY}"
SIZES = {i: len(data) for i, data in FILES.items()}
MORE = [(10, 1, b"abc"), (10, 2, b"!")]


class Objects(Storage):
    """Add conditional tail updates to the existing synthetic S3 double."""

    def put_object(self, *, Bucket, Key, Body, **condition):
        if Key != HOT:
            return super().put_object(Bucket=Bucket, Key=Key, Body=Body, **condition)
        assert Bucket == BUCKET
        self.calls.append(("PUT", Key, condition))
        if self.before.get(Key):
            raise self.before[Key].pop(0)
        expected = {"IfMatch": self.objects[Key][1]} if Key in self.objects else {"IfNoneMatch": "*"}
        if condition != expected:
            raise Error(412)
        self.writes.append(Key)
        tag = f'"{sha256(Body).hexdigest()}"'
        self.objects[Key] = (Body, tag)
        if self.after.get(Key):
            raise self.after[Key].pop(0)
        return {"ETag": tag}


def peer(client):
    return tail.Tail(mirror(client), BASE, SIZES)


class TailTests(unittest.TestCase):
    def setUp(self):
        self.s = Objects()
        self.w = peer(self.s)
        self.empty = self.w.load()
        self.s.calls.clear()
        sleep = patch.object(publish, "sleep")
        self.sleep = sleep.start()
        self.addCleanup(sleep.stop)

    def test_one_put_one_verified_get(self):
        first = self.w.save(pack(), self.empty)
        reader = peer(self.s)
        self.assertEqual(reader.load(), first)
        second = self.w.save(pack(edits=EDITS + MORE), first)
        self.assertEqual(reader.load(), second)
        self.assertEqual(self.s.calls, [
            ("PUT", HOT, {"IfNoneMatch": "*"}), ("GET", HOT),
            ("PUT", HOT, {"IfMatch": first.tag}), ("GET", HOT),
        ])
        self.assertEqual(second.data, pack(edits=EDITS + MORE))
        self.assertEqual(mirror(self.s).load(), EMPTY)
        self.assertEqual(self.s.writes, [HOT, HOT])

    def test_lost_ack_retry_and_competing_save(self):
        stale = peer(self.s)
        empty = stale.load()
        self.s.after[HOT] = [TimeoutError()]
        first = self.w.save(pack(), self.empty)
        self.assertEqual(self.w.save(pack(), self.empty), first)
        self.assertEqual(peer(self.s).save(pack(), self.empty), first)
        self.assertEqual(self.s.writes, [HOT])
        with self.assertRaises(publish.Conflict):
            stale.save(pack(edits=MORE), empty)
        left = stale.load()
        second = self.w.save(pack(edits=EDITS + MORE), first)
        with self.assertRaises(publish.Conflict):
            stale.save(pack(edits=EDITS * 2), left)
        with self.assertRaises(publish.Conflict):
            stale.save(pack(edits=EDITS * 2), left._replace(tag=second.tag))
        with self.assertRaises(publish.Conflict):
            stale.flush(left)
        self.assertEqual(peer(self.s).load(), second)
        self.assertNotIn(REF, self.s.objects)

    def test_retry_only_same_condition_and_bounded(self):
        first = self.w.save(pack(), self.empty)
        self.s.calls.clear()
        self.s.before[HOT] = [Error(429), TimeoutError()]
        second = self.w.save(pack(edits=EDITS + MORE), first)
        put = ("PUT", HOT, {"IfMatch": first.tag})
        self.assertEqual(self.s.calls, [put, put, ("GET", HOT), put])
        self.sleep.assert_called_once()
        for fault in [Error(429), Error(503)]:
            self.s.before[HOT] = [fault] * 4
            with self.assertRaises(OSError):
                self.w.save(pack(edits=EDITS + MORE * 2), second)
            self.assertEqual(len(self.s.before[HOT]), 1)
        self.assertEqual(peer(self.s).load(), second)

    def test_ambiguous_put_cannot_rebase_or_replay_after_failed_read(self):
        original = self.s.put_object

        def race(**kw):
            with patch.object(self.s, "put_object", original):
                peer(self.s).save(pack(edits=MORE), self.empty)
            raise TimeoutError()

        with patch.object(self.s, "put_object", race), self.assertRaises(publish.Conflict):
            self.w.save(pack(), self.empty)
        first = self.w.load()
        self.s.after[HOT] = [TimeoutError()]
        data = pack(edits=MORE + EDITS)
        with patch.object(self.s, "get_object", side_effect=Error(403)), self.assertRaises(OSError):
            self.w.save(data, first)
        self.assertEqual(self.s.writes, [HOT, HOT])
        self.assertEqual(self.w.save(data, first).data, data)
        self.assertEqual(self.s.writes, [HOT, HOT])

    def test_invalid_pack_range_and_envelope(self):
        for bad in [b"", pack(base=bytes(32)), pack(edits=[(2, 9, b"x")]),
                    pack()[:-1], pack() + b"!", pack(sequence=2)]:
            with self.assertRaises(ValueError):
                self.w.save(bad, self.empty)
        self.assertFalse(self.s.writes)
        first = self.w.save(pack(), self.empty)
        with self.assertRaises(publish.Conflict):
            self.w.save(pack(edits=MORE), first)
        with self.assertRaises(publish.Conflict):
            self.w.save(pack((b"x" * 32, None), 2, EDITS + MORE), first)
        data, tag = self.s.objects[HOT]
        for bad in [data[:-1], data + b"!", data[:8] + b"\1" + data[9:],
                    tail._encode(first._replace(data=pack(base=bytes(32)))),
                    tail._encode(first._replace(data=pack(edits=[(10, 8, b"!")])))]:
            self.s.objects[HOT] = bad, tag
            with self.assertRaises((ValueError, OSError)):
                peer(self.s).load()
        stream = io.BytesIO(data)
        obj = {"ContentLength": tail.LIMIT + 1, "Body": stream, "ETag": tag}
        with patch.object(self.s, "get_object", return_value=obj), self.assertRaises(OSError):
            peer(self.s).load()
        self.assertTrue(stream.closed)

    def reject(self, call, *args):
        before = self.s.objects.copy()
        self.s.calls.clear()
        with self.assertRaises(ValueError):
            call(*args)
        self.assertEqual(self.s.objects, before)
        self.assertFalse(any(op[0] == "PUT" for op in self.s.calls))

    def test_trusted_binding_and_late_invalid_pending_edit(self):
        bare = publish.Mirror(self.s, BUCKET, PREFIX)
        self.reject(tail.Tail, bare, BASE, SIZES)
        self.reject(tail.Tail, mirror(self.s), b"!" * 32, SIZES)
        self.reject(tail.Tail, mirror(self.s), BASE, {2: 10, 10: 8})
        sizes = SIZES.copy()
        bound = publish.Mirror(self.s, BUCKET, PREFIX, base=BASE, sizes=sizes)
        writer = tail.Tail(bound, BASE, sizes)
        sizes.update({7: 1, 2: 10, 10: 9})
        first = writer.save(pack(), writer.load())
        for bad in [(7, 0, b"x"), (2, 9, b"x"), (10, 7, b"xx")]:
            data = pack(edits=EDITS + [bad])
            self.reject(writer.save, data, first)
            self.assertEqual(self.s.calls, [])
            valid = self.s.objects[HOT]
            self.s.objects[HOT] = tail._encode(first._replace(data=data)), '"damaged"'
            self.reject(peer(self.s).load)
            self.reject(peer(self.s).save, data, first)
            self.s.objects[HOT] = valid
        self.assertEqual(writer.load(), first)

    def test_cold_rejects_bad_oldest_even_on_sealed_recovery(self):
        for oldest in [pack(edits=[(7, 0, b"x")]), pack(edits=[(2, 9, b"x")]),
                       pack(edits=[(10, 7, b"xx")]), pack(base=b"!" * 32)]:
            middle = pack((sha256(oldest).digest(), None), 2)
            ref = sha256(middle).digest(), '"ref"'
            pending = pack(ref, 3, MORE)
            self.s.objects = {key(oldest): (oldest, "a"), key(middle): (middle, "b"), REF: ref}
            self.reject(peer(self.s).load)
            for sealed in (False, True):
                head = tail.Head(tail.Anchor(), pending, sealed, '"bad"')
                self.s.objects[HOT] = tail._encode(head), head.tag
                self.reject(peer(self.s).load)
                self.assertEqual(self.s.calls, [("GET", HOT), ("GET", key(middle)),
                                                 ("GET", key(oldest))])
                self.reject(peer(self.s).flush, head)

    def test_real_edit_limit_counts_prior_pack_once_and_every_pending_edit(self):
        old = mirror(self.s).publish(pack(edits=[(2, 0, b"x")] * 65535), EMPTY)
        start = self.w.load()
        pending = pack(old, 2, [(2, 1, b"a")])
        full = self.w.save(pending, start)
        self.assertEqual(peer(self.s).load(), full)
        over = pack(old, 2, [(2, 1, b"a"), (2, 2, b"b")])
        self.reject(self.w.save, over, full)
        valid = self.s.objects[HOT]
        self.s.objects[HOT] = tail._encode(full._replace(data=over)), '"oversize"'
        self.reject(peer(self.s).load)
        self.s.objects[HOT] = valid
        sealed = self.w.flush(full)
        self.assertEqual(sealed.promoted().edits, 65536)
        self.reject(self.w.save, pack((sealed.digest, None), 3, MORE), sealed)

    def test_cold_reserves_pending_bytes_through_oldest_and_seal(self):
        legacy = mirror(self.s)
        oldest = pack(edits=[(2, 0, b"abc")])
        middle = pack(legacy.publish(oldest, EMPTY), 2, MORE)
        ref = legacy.publish(middle, legacy.load())
        writer = peer(self.s)
        start = writer.load()
        data = pack(ref, 3, EDITS)
        encoded = len(oldest) + len(middle) + len(data)
        wal = 40 + 3 * 96 + (1 + len(MORE) + len(EDITS)) * 48 + 3 + sum(
            len(body) for _, _, body in MORE + EDITS
        )
        for module, name, size in [(apply, "MAX_BYTES", encoded), (publish, "MAX_WAL", wal)]:
            with patch.object(module, name, size - 1):
                self.reject(writer.save, data, start)
                self.assertEqual(self.s.calls, [])
        with patch.object(apply, "MAX_BYTES", encoded), patch.object(publish, "MAX_WAL", wal):
            full = writer.save(data, start)
            self.assertEqual(peer(self.s).load(), full)
        get = self.s.get_object
        for module, name, size in [(apply, "MAX_BYTES", encoded), (publish, "MAX_WAL", wal)]:
            stream = io.BytesIO(oldest)

            def checked(**kw):
                if kw["Key"] == key(oldest):
                    return {"ContentLength": len(oldest), "Body": stream}
                return get(**kw)

            with patch.object(module, name, size - 1):
                self.reject(writer.flush, full)
                self.assertEqual(self.s.calls, [])
                with (patch.object(self.s, "get_object", checked),
                      patch.object(stream, "read", side_effect=AssertionError) as read):
                    self.reject(peer(self.s).load)
                    read.assert_not_called()
                    self.assertTrue(stream.closed)
        with patch.object(apply, "MAX_BYTES", encoded), patch.object(publish, "MAX_WAL", wal):
            self.assertEqual(writer.flush(full).digest, sha256(data).digest())

    def test_exact_size_limit_and_aggregate_receiver_budget(self):
        n = tail.MAX_DATA - 88 - 16
        base = fingerprint({1: bytes(n+1)})
        bound = publish.Mirror(self.s, BUCKET, PREFIX, base=base, sizes={1: n+1})
        w = tail.Tail(bound, base, {1: n+1})
        start = w.load()
        with self.assertRaises(ValueError):
            w.save(pack(edits=[(1, 0, bytes(n+1))], base=base), start)
        full = w.save(pack(edits=[(1, 0, bytes(n))], base=base), start)
        self.assertEqual(len(self.s.objects[HOT][0]), tail.LIMIT)
        sealed = w.flush(full)
        small = pack((sealed.digest, None), 2, [(1, 0, b"x")], base)
        for field, limit in [("MAX_BYTES", len(full.data)), ("MAX_EDITS", 1)]:
            with patch.object(apply, field, limit), self.assertRaises(ValueError):
                w.save(small, sealed)
        self.assertEqual(w.load(), sealed)

    def test_seal_fences_inflight_writer_and_recovers_interrupted_flush(self):
        first = self.w.save(pack(), self.empty)
        slow = peer(self.s)
        old = slow.load()
        self.s.after[HOT] = [TimeoutError()]
        self.s.before[key(pack())] = [Error(403)]
        with self.assertRaises(OSError):
            self.w.flush(first)
        self.assertNotIn(REF, self.s.objects)
        with self.assertRaises(publish.Conflict):
            slow.save(pack(edits=EDITS + MORE), old)
        helper = peer(self.s)
        sealed = helper.load()
        self.assertTrue(sealed.sealed)
        next_pack = pack((sealed.digest, None), 2, MORE)
        with self.assertRaises(publish.Conflict):
            helper.save(next_pack, sealed)
        self.s.after[REF] = [Error(503)]
        confirmed = helper.flush(sealed)
        self.assertEqual(self.w.flush(first), confirmed)
        self.assertEqual(self.s.writes.count(REF), 1)
        next_head = helper.save(next_pack, confirmed)
        self.assertEqual(peer(self.s).load(), next_head)
        with self.assertRaises(publish.Conflict):
            self.w.save(pack((sealed.digest, None), 2), confirmed)

    def test_flush_before_pin_preserves_legacy_history(self):
        old = mirror(self.s)
        v1 = old.publish(pack(), EMPTY)
        history.pin(old, "old", BASE, SIZES, expected=v1[0])
        writer = peer(self.s)
        anchor = writer.load()
        pending = writer.save(pack(v1, 2, MORE), anchor)
        self.assertEqual(old.load(), v1)
        with self.assertRaises(publish.Conflict):
            history.pin(old, "early", BASE, SIZES, expected=pending.digest)
        flushed = writer.flush(pending)
        expected = history.pin(old, "saved", BASE, SIZES, expected=flushed.digest)
        third = writer.save(pack((flushed.digest, None), 3), flushed)
        self.assertEqual(old.load()[0], expected)
        writer.flush(third)
        self.assertEqual(history.resolve(old, "old", BASE, SIZES).edits, EDITS)
        saved = history.resolve(old, "saved", BASE, SIZES, expected=expected)
        self.assertEqual(saved.edits, EDITS + MORE)
        self.assertEqual(old.load()[0], third.digest)
        self.s.objects[key(pack())] = b"corrupt", "bad"
        with self.assertRaises(ValueError):
            peer(self.s).load()

    def test_lost_promotion_confirmation_recovers_without_another_put(self):
        head = self.w.save(pack(), self.empty)
        self.s.after[REF] = [TimeoutError()]
        get = self.s.get_object

        def outage(**kw):
            if kw["Key"] == REF and REF in self.s.objects:
                raise Error(403)
            return get(**kw)

        with patch.object(self.s, "get_object", outage), self.assertRaises(OSError):
            self.w.flush(head)
        self.s.calls.clear()
        recovered = peer(self.s)
        self.assertEqual(recovered.flush(head).digest, head.digest)
        self.assertTrue(all(op[0] == "GET" for op in self.s.calls))
        self.assertEqual(self.s.writes.count(REF), 1)

    def test_observer_checks_cross_flush_prefix_and_detects_rollback(self):
        head = self.w.save(pack(), self.empty)
        reader = peer(self.s)
        self.assertEqual(reader.load(), head)
        old = self.s.objects[HOT]
        longer = self.w.save(pack(edits=EDITS + MORE), head)
        archived = self.w.flush(longer)
        new = self.w.save(pack((archived.digest, None), 2), archived)
        self.s.calls.clear()
        self.assertEqual(reader.load(), new)
        self.assertEqual(reader.load(), new)
        self.assertEqual(self.s.calls, [("GET", HOT), ("GET", key(longer.data)), ("GET", HOT)])
        self.s.objects[HOT] = old
        with self.assertRaises((publish.Conflict, ValueError)):
            reader.load()
        del self.s.objects[HOT]
        with self.assertRaises(publish.Conflict):
            reader.load()

    def test_divergent_legacy_writer_stops_promotion(self):
        first = self.w.save(pack(), self.empty)
        rival = mirror(self.s).publish(pack(edits=MORE), EMPTY)
        with self.assertRaises(publish.Conflict):
            self.w.flush(first)
        self.assertEqual(mirror(self.s).load(), rival)
        self.assertTrue(peer(self.s).load().sealed)

    @unittest.skipUnless(os.getenv("DRIFT_TEST_MOTO") == "1", "enable loopback Moto")
    def test_real_boto3_wire(self):
        with loopback() as client:
            a, b = peer(client), peer(client)
            start, old = a.load(), b.load()
            first = a.save(pack(), start)
            with self.assertRaises(publish.Conflict):
                b.save(pack(edits=MORE), old)
            self.assertEqual(b.load(), first)
            second = b.save(pack(edits=EDITS + MORE), first)
            flushed = a.flush(a.load())
            self.assertEqual(flushed.digest, second.digest)
            history.pin(a.mirror, "wire", BASE, SIZES, expected=flushed.digest)
            self.assertEqual(history.resolve(b.mirror, "wire", BASE, SIZES).edits, EDITS + MORE)

    @unittest.skipUnless(os.getenv("ASTRA_PACK_BIN") and os.getenv("ASTRA_LAYER_BIN"),
                         "supply both native binaries")
    def test_cumulative_native_export_and_cold_replay(self):
        import subprocess
        import tempfile
        from scripts.layer_client import Layer

        binary, exporter = os.environ["ASTRA_LAYER_BIN"], os.environ["ASTRA_PACK_BIN"]
        with tempfile.TemporaryDirectory() as tmp:
            source, dest = Path(tmp) / "writer", Path(tmp) / "reader"
            for root in (source, dest):
                (root / "base").mkdir(parents=True, mode=0o700)
                for ident, body in FILES.items():
                    (root / "base" / str(ident)).write_bytes(body)
            wal = source / "layer.wal"
            with Layer(binary, source) as local:
                self.assertEqual(local.size(2), SIZES[2])
                start = wal.stat().st_size
                head = self.empty
                for edits in (EDITS, MORE):
                    apply.apply_edits(local, edits)
                    data = subprocess.check_output(
                        [exporter, source, str(start), str(wal.stat().st_size), apply.ZERO.hex(), "1"],
                        env={}, timeout=20,
                    )
                    head = self.w.save(data, head)
                expected = {i: local.read(i, 0, n) for i, n in SIZES.items()}
            self.assertEqual(peer(self.s).load().data, pack(edits=EDITS + MORE))
            durable = self.w.flush(head)
            history.pin(self.w.mirror, "native", BASE, SIZES, expected=durable.digest)
            saved = history.resolve(mirror(self.s), "native", BASE, SIZES, expected=durable.digest)
            with Layer(binary, dest) as receiver:
                apply.apply_edits(receiver, saved.edits)
            with Layer(binary, dest, readonly=True) as cold:
                self.assertEqual({i: cold.read(i, 0, n) for i, n in SIZES.items()}, expected)


class Model(Objects):
    """Count real calls against a deterministic, serial virtual network clock."""

    def __init__(self, rtt, throttle):
        super().__init__()
        self.rtt, self.throttle = rtt, throttle
        self.now = self.transferred = self.rejections = 0
        self.last = {}

    def charge(self, size):
        self.transferred += size
        self.now += self.rtt + 1000 * size / (10 << 20)

    def sleep(self, seconds):
        self.now += 1000 * seconds

    def get_object(self, **kw):
        self.charge(len(self.objects.get(kw["Key"], (b"",))[0]))
        return super().get_object(**kw)

    def put_object(self, **kw):
        self.charge(len(kw["Body"]))
        k = kw["Key"]
        if self.throttle and k in self.last and self.now - self.last[k] < 1000:
            self.rejections += 1
            self.calls.append(("PUT", k, "throttled"))
            raise Error(429)
        reply = super().put_object(**kw)
        self.last[k] = self.now
        return reply


def simulate(n, hot, rtt, throttle):
    s = Model(rtt, throttle)
    base, sizes = fingerprint({1: bytes(n * 4096)}), {1: n * 4096}
    writer = publish.Mirror(s, BUCKET, PREFIX, base=base, sizes=sizes)
    reader = publish.Mirror(s, BUCKET, PREFIX, base=base, sizes=sizes)
    if hot:
        writer, reader = tail.Tail(writer, base, sizes), tail.Tail(reader, base, sizes)
    previous = writer.load()
    s.calls.clear()
    s.now = s.transferred = 0
    edits, saves, polls = [], [], []
    with patch.object(publish, "sleep", s.sleep), patch.object(publish.secrets, "randbelow", return_value=125):
        for i in range(n):
            edits.append((1, i * 4096, bytes([i + 1]) * 4096))
            before = s.now
            if hot:
                data = pack(edits=edits, base=base)
                previous = writer.save(data, previous)
            else:
                data = pack(previous, i + 1, edits[-1:], base)
                previous = writer.publish(data, previous)
            saves.append(s.now - before)
            before = s.now
            if hot:
                if reader.load().data != data:
                    raise AssertionError("wrong cumulative readback")
            else:
                digest, _ = reader.load()
                fetched = reader.fetch(digest)
                if fetched != data:
                    raise AssertionError("wrong immutable readback")
                apply.parse_pack(fetched, digest, base, sizes)
            polls.append(s.now - before)

        before = s.now
        digest = writer.flush(previous).digest if hot else previous[0]
        flush = s.now - before
        before = s.now
        history.pin(writer.mirror if hot else writer, "bench", base, sizes, expected=digest)
        return (median(saves), median(polls), flush, s.now - before, s.now,
                len(s.calls), s.transferred, s.rejections)


class ModelTests(unittest.TestCase):
    def test_includes_flush_pin_and_retry_costs(self):
        base, hot = [simulate(12, mode, 80, False) for mode in (False, True)]
        self.assertEqual((base[5], hot[5]), (75, 33))
        self.assertLess(hot[4], base[4])
        self.assertGreater(hot[6], base[6])
        self.assertEqual(simulate(12, True, 80, True)[7], 12)
        self.assertGreater(simulate(1, True, 80, False)[4], simulate(1, False, 80, False)[4])


if __name__ == "__main__":
    if sys.argv[1:] == ["--simulate"]:
        print("saves RTT_ms throttle hot save_p50 poll_p50 flush pin total_ms requests bytes 429s")
        for count, rtt, throttle in [(1, 80, False), (12, 40, False), (12, 80, False),
                                     (12, 150, False), (1, 80, True), (12, 80, True)]:
            for mode in [False, True]:
                row = simulate(count, mode, rtt, throttle)
                print(count, rtt, int(throttle), int(mode), *(round(x, 2) for x in row))
    else:
        unittest.main()
