"""Synthetic APACK01 vectors. Set ASTRA_LAYER_BIN for a real two-root replay."""

import errno
import hashlib
import os
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from labs.layer_sync import apply


def digest(data):
    return hashlib.sha256(data).digest()


FILES = {10: b"abcdefghij", 2: b"01234567"}
SIZES = {fid: len(data) for fid, data in FILES.items()}
BASE = digest(b"ABASE01\n" + b"".join(
    struct.pack("<IQ", fid, len(data)) + digest(data) for fid, data in sorted(FILES.items())
))
ZERO = bytes(32)
FIRST = [(10, 2, b"XY"), (2, 0, b"89"), (10, 3, b"W")]
NEXT = [(10, 1, b"hello"), (10, 4, b"!"), (2, 7, b"*")]


def pack(edits=FIRST, parent=ZERO, seq=1, base=BASE):
    return b"APACK01\n" + base + parent + struct.pack("<QQ", seq, len(edits)) + b"".join(
        struct.pack("<IIQ", fid, len(data), off) + data for fid, off, data in edits
    )


def chain(*objects, anchor=ZERO, seq=0):
    store = {"layers/" + digest(raw).hex(): raw for raw in objects}
    return apply.verify_chain(store.__getitem__, digest(objects[-1]), anchor, seq, BASE, SIZES)


class Receive(unittest.TestCase):
    def test_wire_vector_and_exact_digest(self):
        raw = pack()
        self.assertEqual(BASE.hex(), "2935d75b33c48819ddeae4c2acd7ab6b8abd858b1ae0a52881494e78342d8cec")
        self.assertEqual(digest(raw).hex(), "883da30317444fccbcf70811adea51c09d9ee1ebcb443d4546422ba22943f6a8")
        self.assertEqual(apply.parse_pack(raw, digest(raw), BASE, SIZES), (ZERO, 1, FIRST))
        for bad in (raw[:-1] + b"?", bytearray(raw), None):
            with self.assertRaises(ValueError):
                apply.parse_pack(bad, digest(raw), BASE, SIZES)
        with self.assertRaises(ValueError):
            apply.parse_pack(raw, digest(raw)[:-1], BASE, SIZES)

    def test_rehashed_truncations_trailing_bytes_and_bad_headers(self):
        raw = pack()
        malformed = [raw[:n] for n in range(len(raw))]
        malformed += [
            b"!" + raw[1:], raw + b"x", pack([]), pack(base=digest(b"wrong")),
            pack(seq=0), pack(seq=2), pack(parent=digest(b"unexpected")),
            raw[:80] + struct.pack("<Q", 65537) + raw[88:],
            raw[:92] + struct.pack("<I", 0xFFFFFFFF) + raw[96:],
        ]
        for bad in malformed:
            with self.subTest(length=len(bad)), self.assertRaises(ValueError):
                apply.parse_pack(bad, digest(bad), BASE, SIZES)

    def test_extent_and_size_table_validation(self):
        for edit in [(0, 0, b"a"), (3, 0, b"a"), (10, 0, b""), (2, 8, b"a"),
                     (2, 7, b"ab"), (10, 2**64 - 1, b"a")]:
            with self.subTest(edit=edit), self.assertRaises(ValueError):
                chain(pack([edit]))
        for sizes in ({10: -1}, {10: 2**64}, {1_000_001: 8}, {True: 1}, {10: False}):
            raw = pack([(next(iter(sizes)), 0, b"x")])
            with self.assertRaises(ValueError):
                apply.parse_pack(raw, digest(raw), BASE, sizes)
        payload = bytes(4 << 20)
        for data in (payload, payload + b"x"):
            raw = pack([(1_000_000, 0, data)])
            args = (raw, digest(raw), BASE, {1_000_000: len(data)})
            if data is payload:
                self.assertEqual(apply.parse_pack(*args)[2], [(1_000_000, 0, payload)])
            else:
                with self.assertRaises(ValueError):
                    apply.parse_pack(*args)

    def test_order_anchor_and_retry_no_fetch(self):
        first = pack()
        second = pack(NEXT, digest(first), 2)
        self.assertEqual(chain(first, second), (2, FIRST + NEXT))
        self.assertEqual(chain(second, anchor=digest(first), seq=1), (2, NEXT))
        for head, seq in [(ZERO, 0), (digest(second), 2)]:
            self.assertEqual(apply.verify_chain(self.fail, head, head, seq, BASE, SIZES), (seq, []))

    def test_nonzero_anchor_fetches_only_the_verified_suffix(self):
        anchor = digest(b"trusted checkpoint")
        second = pack(NEXT, anchor, 2)
        third = pack(FIRST, digest(second), 3)
        fourth = pack(NEXT, digest(third), 4)
        keys = ["layers/" + digest(raw).hex() for raw in (fourth, third, second)]
        fetch = Mock(side_effect=dict(zip(keys, (fourth, third, second))).__getitem__)
        result = apply.verify_chain(fetch, digest(fourth), anchor, 1, BASE, SIZES)
        self.assertEqual(result, (4, NEXT + FIRST + NEXT))
        self.assertEqual([call.args[0] for call in fetch.call_args_list], keys)

    def test_reject_forks_gaps_stale_heads_wrong_base_and_wrong_object(self):
        first = pack()
        other = pack(NEXT)
        second = pack(NEXT, digest(first), 2)
        for head, anchor, seq in [
            (ZERO, digest(first), 1), (digest(first), digest(second), 2),
            (digest(second), digest(other), 1), (digest(first), digest(other), 1),
            (ZERO, ZERO, 1), (ZERO, digest(first), 0), (ZERO, ZERO, False),
            (ZERO, ZERO[:-1], 0), (ZERO[:-1], ZERO, 0),
        ]:
            with self.assertRaises(ValueError):
                apply.verify_chain(lambda _: second if head == digest(second) else first,
                                   head, anchor, seq, BASE, SIZES)
        bad_base = pack(base=digest(b"other"))
        for objects in [(first, pack(NEXT, digest(first), 3)),
                        (bad_base, pack(NEXT, digest(bad_base), 2))]:
            with self.assertRaises(ValueError):
                chain(*objects)
        with self.assertRaises(ValueError):
            apply.verify_chain(lambda _: first, digest(second), ZERO, 0, BASE, SIZES)
        with self.assertRaises(KeyError):
            chain(second)

    def test_budgets_cover_the_entire_suffix(self):
        first = pack()
        second = pack(NEXT, digest(first), 2)
        with patch.object(apply, "MAX_BYTES", len(first) + len(second) - 1):
            with self.assertRaises(ValueError):
                chain(first, second)
        with patch.object(apply, "MAX_BYTES", len(first) - 1):
            with self.assertRaises(ValueError):
                apply.parse_pack(first, digest(first), BASE, SIZES)
        full = pack([(2, 0, b"x")] * 65_536)
        self.assertEqual(len(chain(full)[1]), 65_536)
        with self.assertRaises(ValueError):
            chain(full, pack(NEXT, digest(full), 2))
        with self.assertRaises(ValueError):
            chain(pack(NEXT, digest(first), 65_537))

    def test_preflight_all_ranges_and_do_not_retry_failed_writes(self):
        client = Mock()
        client.size.side_effect = SIZES.__getitem__
        apply.apply_edits(client, [])
        self.assertFalse(client.mock_calls)
        for invalid in [(2, 7, b"xx"), (10, -1, b"a"), (2, 1, b""), (True, 0, b"a")]:
            with self.assertRaises(ValueError):
                apply.apply_edits(client, FIRST + [invalid])
        client.write.assert_not_called()
        client.write.return_value = 1
        with self.assertRaises(OSError):
            apply.apply_edits(client, FIRST)
        client.write.assert_called_once_with(*FIRST[0])
        client.sync.assert_not_called()
        client.reset_mock()
        client.write.side_effect = lambda fid, off, data: len(data)
        client.sync.side_effect = OSError("uncertain sync")
        with self.assertRaises(OSError):
            apply.apply_edits(client, FIRST)
        self.assertEqual([c.args for c in client.write.call_args_list], FIRST)
        self.assertEqual(client.size.call_count, len(FILES))
        client.sync.assert_called_once_with()

    @unittest.skipUnless(os.environ.get("ASTRA_LAYER_BIN"), "requires the Blood layer and client")
    def test_interrupted_staging_cannot_commit_a_prefix_on_close(self):
        from scripts.layer_client import Layer

        binary = os.environ["ASTRA_LAYER_BIN"]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "base").mkdir()
            for fid, data in FILES.items():
                (root / "base" / str(fid)).write_bytes(data)
            with Layer(binary, root) as writer:
                apply.apply_edits(writer, FIRST)
            wal = root / "layer.wal"
            before = wal.read_bytes()
            for k, failure in ((1, KeyboardInterrupt()), (2, OSError(errno.EIO, "write")),
                               (2, None), (3, KeyboardInterrupt())):
                with self.subTest(k=k, failure=failure):
                    count = 0

                    def interrupt(*args):
                        nonlocal count
                        count += 1
                        length = write(*args)
                        if count == k:
                            if failure is None:
                                return length - 1
                            raise failure
                        return length

                    with self.assertRaises(type(failure) if failure else OSError):
                        with Layer(binary, root) as writer:
                            write = writer.write
                            writer.write = interrupt
                            apply.apply_edits(writer, NEXT)
                    self.assertEqual(count, k)
                    self.assertEqual(wal.read_bytes(), before)
                    with Layer(binary, root, readonly=True) as reader:
                        self.assertEqual(reader.read(10, 0, 10), b"abXWefghij")

    @unittest.skipUnless(os.environ.get("ASTRA_LAYER_BIN"), "requires the Blood layer and client")
    def test_real_layer_replay_against_distinct_local_file_identities(self):
        from scripts.layer_client import Layer

        first = pack()
        _, edits = chain(first, pack(NEXT, digest(first), 2))
        binary = os.environ["ASTRA_LAYER_BIN"]
        with tempfile.TemporaryDirectory() as tmp:
            roots = [Path(tmp).resolve() / name for name in ("a", "b")]
            for root in roots:
                (root / "base").mkdir(parents=True)
                for fid, data in FILES.items():
                    (root / "base" / str(fid)).write_bytes(data)
                with Layer(binary, root) as writer:
                    apply.apply_edits(writer, edits)
                    with Layer(binary, root, readonly=True) as reader:
                        self.assertEqual(reader.read(10, 0, 10), b"ahel!oghij")
                with Layer(binary, root, readonly=True) as reader:
                    self.assertEqual(reader.read(2, 0, 8), b"8923456*")
                for fid, data in FILES.items():
                    self.assertEqual((root / "base" / str(fid)).read_bytes(), data)
            self.assertNotEqual(*(p.joinpath("base/2").stat().st_ino for p in roots))


if __name__ == "__main__":
    unittest.main()
