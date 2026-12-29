"""Replay eligibility is fixed before either READ barrier can delay a WRITE."""

import os
import socket
import sys
import unittest
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import nfs
from nfs import _opaque, _q, _u
from test_nfs import MemoryFS


class ReplayTests(unittest.TestCase):
    def setUp(self):
        self.fs = MemoryFS()
        self.protocol = nfs._Protocol(self.fs, True, None)
        self.now = 100
        clock = patch.object(nfs, "time", SimpleNamespace(monotonic=lambda: self.now))
        clock.start()
        self.addCleanup(clock.stop)
        self.old = self.write(1, b"older")
        self.saved = self.protocol.request(self.old)
        self.protocol.request(self.write(2, b"newer"))
        self.now = 159

    def rpc(self, xid, proc, args):
        auth = _u(0) + _opaque(b"local") + _u(os.getuid(), os.getgid(), 0)
        header = _u(xid, 0, 2, nfs._NFS, 3, proc, 1) + _opaque(auth) + _u(0, 0)
        return header + _opaque(self.protocol.handle(2)) + _q(0) + args

    def write(self, xid, data):
        return self.rpc(xid, 7, _u(len(data), 0) + _opaque(data))

    def test_worker_wait_does_not_age_a_received_write(self):
        # Advance exactly as the worker drains the READ, after decoding both records.
        result = Future.result

        def drain(future):
            self.now = 161
            return result(future)

        server, peer = socket.socketpair()
        with server, peer, patch.object(Future, "result", drain):
            for call in (self.rpc(3, 6, _u(5)), self.old):
                peer.sendall(_u(0x80000000 | len(call)) + call)
            peer.shutdown(socket.SHUT_WR)
            nfs._Worker(server, (), SimpleNamespace(protocol=self.protocol))
            server.shutdown(socket.SHUT_WR)
            self.assertTrue(nfs._record(peer).endswith(_opaque(b"newer")))
            self.assertEqual(nfs._record(peer), self.saved)
        self.assertEqual(self.now, 161)
        self.assertEqual(len(self.fs.writes), 2)
        self.assertEqual(self.fs.read(2, 0, 5), b"newer")

    def test_protocol_wait_and_exact_expiry(self):
        def drain(predicate):
            self.now = 160
            return predicate()

        with patch.object(self.protocol._idle, "wait_for", drain):
            self.assertEqual(self.protocol.request(self.old), self.saved)
        self.assertEqual(len(self.fs.writes), 2)
        # A new arrival at exactly 60 seconds must miss. A hit never renews the TTL.
        self.protocol.request(self.old)
        self.assertEqual(len(self.fs.writes), 3)

    def test_reply_cap(self):
        for xid in range(3, 258):
            self.protocol.request(self.write(xid, b"other"))
        self.assertEqual(len(self.protocol.replies), 256)
        self.protocol.request(self.old)
        self.assertEqual(len(self.fs.writes), 258)


if __name__ == "__main__":
    unittest.main()
