"""Single-stream NFS scheduling and framing tests. No mounts or listeners."""

import contextlib
import os
from pathlib import Path
import queue
import socket
import struct
import sys
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import nfs
from nfs import _u


def call(xid, proc, program=nfs._NFS, version=3):
    return _u(xid, 0, 2, program, version, proc, 0, 0, 0, 0)


def frame(data):
    return _u(len(data) | 0x80000000) + data


def receive(peer):
    deadline = time.monotonic() + 2
    marker, = struct.unpack("!I", nfs._receive(peer, 4, deadline))
    if not 0x80000000 <= marker <= 0x80000000 + nfs._RECORD:
        raise AssertionError("invalid or fragmented reply")
    return bytes(nfs._receive(peer, marker & 0x7fffffff, deadline))


class WorkerTests(unittest.TestCase):
    @contextlib.contextmanager
    def stream(self, request, *gates):
        peer, client = socket.socketpair()
        errors = []

        def run():
            try:
                with client:
                    nfs._Worker(client, None, SimpleNamespace(protocol=SimpleNamespace(request=request)))
            except BaseException as exc:
                errors.append(exc)

        with peer:
            peer.settimeout(2)
            client.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
            worker = threading.Thread(target=run, daemon=True)
            worker.start()
            try:
                yield peer, client, worker
            finally:
                for gate in gates:
                    gate.set()
                with contextlib.suppress(OSError):
                    peer.shutdown(socket.SHUT_RDWR)
                peer.close()
                worker.join(3)
                self.assertFalse(worker.is_alive(), "worker did not drain")
                if errors:
                    raise errors[0]

    def test_both_probes_overtake_a_blocked_read_and_drain_on_half_close(self):
        entered, release = threading.Event(), threading.Event()
        cold, warm, attrs = call(1, 6), call(2, 6), call(3, 1)

        def request(data):
            if data == cold:
                entered.set()
                release.wait(4)
            return data

        with self.stream(request, release) as (peer, client, worker):
            peer.sendall(frame(cold))
            self.assertTrue(entered.wait(2))
            peer.sendall(_u(7) + warm[:7] + frame(warm[7:]) + frame(attrs))
            self.assertCountEqual([receive(peer), receive(peer)], [warm, attrs])
            self.assertFalse(os.get_blocking(client.fileno()))
            peer.shutdown(socket.SHUT_WR)
            release.set()
            self.assertEqual(receive(peer), cold)
            worker.join(2)
            self.assertFalse(worker.is_alive())
            self.assertEqual(peer.recv(1), b"")

    def test_non_parallel_calls_are_two_way_barriers(self):
        first, last = call(1, 6), call(3, 1)
        for middle in (call(2, 7), call(2, 4), call(2, 1, nfs._MOUNT), call(2, 6, version=2),
                       _u(2, 1, 2, nfs._NFS, 3, 6) + bytes(16), call(2, 1)[:24], _u(2)):
            entered = {data: threading.Event() for data in (first, middle, last)}
            gates = {data: threading.Event() for data in (first, middle)}

            def request(data):
                entered[data].set()
                if data in gates:
                    gates[data].wait(4)
                return data

            with self.subTest(middle=middle), self.stream(request, *gates.values()) as (peer, _, _):
                peer.sendall(frame(first) + frame(middle) + frame(last))
                self.assertTrue(entered[first].wait(2))
                self.assertFalse(entered[middle].wait(0.04))
                gates[first].set()
                self.assertTrue(entered[middle].wait(2))
                self.assertFalse(entered[last].wait(0.04))
                gates[middle].set()
                self.assertEqual([receive(peer) for _ in range(3)], [first, middle, last])

    def test_full_window_stops_reading_and_large_replies_never_interleave(self):
        limit = nfs._Worker._LIMIT
        calls = [call(i, 6) for i in range(3 * limit)]
        admitted = queue.Queue()
        release = threading.Event()
        original = nfs._record

        def record(reader, record_type):
            data = original(reader, record_type)
            admitted.put(data)
            return data

        def reply(data):
            return data[:4] * (nfs._READ // 4)

        def request(data):
            release.wait(4)
            return reply(data)

        with patch.object(nfs, "_record", record), self.stream(request, release) as (peer, _, _):
            peer.sendall(b"".join(map(frame, calls)))
            self.assertEqual([admitted.get(timeout=2) for _ in range(limit)], calls[:limit])
            with self.assertRaises(queue.Empty):
                admitted.get(timeout=0.05)
            release.set()
            self.assertCountEqual([receive(peer) for _ in calls], list(map(reply, calls)))

    def test_protocol_still_checks_credentials_and_malformed_records(self):
        protocol = nfs._Protocol(None, False, None)
        with self.stream(protocol.request) as (peer, _, worker):
            truncated_auth = call(2, 1)[:28] + _u(16, 0, 0)
            peer.sendall(frame(call(1, 6)) + frame(truncated_auth) + frame(_u(3)))
            self.assertCountEqual([receive(peer) for _ in range(3)], [
                _u(1, 1, 1, 1, 5), _u(2, 1, 0, 0, 0, 4), _u(3, 1, 0, 0, 0, 4)])
            peer.sendall(_u(nfs._RECORD + 1))
            worker.join(2)
            self.assertFalse(worker.is_alive())

    def test_send_failure_wakes_idle_reader(self):
        with self.stream(bytes) as (peer, client, worker):
            client.shutdown(socket.SHUT_WR)
            peer.sendall(frame(call(1, 6)))
            worker.join(2)
            self.assertFalse(worker.is_alive())

    def test_shutdown_interrupts_a_blocked_send(self):
        with self.stream(lambda _: bytes(nfs._READ)) as (peer, client, worker):
            peer.sendall(frame(call(1, 6)))
            self.assertTrue(peer.recv(1, socket.MSG_PEEK))
            client.shutdown(socket.SHUT_RDWR)
            worker.join(2)
            self.assertFalse(worker.is_alive())

    def test_server_shutdown_waits_for_pending_read(self):
        entered, release = threading.Event(), threading.Event()

        def request(data):
            entered.set()
            release.wait(4)
            return data

        with self.stream(request, release) as (peer, client, worker):
            peer.sendall(frame(call(1, 6)))
            self.assertTrue(entered.wait(2))
            client.shutdown(socket.SHUT_RDWR)
            worker.join(0.05)
            self.assertTrue(worker.is_alive())
            release.set()
            worker.join(2)
            self.assertFalse(worker.is_alive())


if __name__ == "__main__":
    unittest.main()
