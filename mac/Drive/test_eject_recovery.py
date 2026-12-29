"""Exercise serve() and Volume's real shutdown path without mounting anything."""

import contextlib
import errno
import os
import sys
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import drive
import nfs


class EjectRecovery(unittest.TestCase):
    def setUp(self):
        self.now = 100
        self.events = []
        self.status = []
        self.visible = False
        self.flushes = 0
        self.flush_started = False
        self.spawn_failures = 0
        self.inspect_failures = 0
        self.inspect_after_busy = 0
        self.busy_once = True
        self.issued = []
        self.stopping = threading.Event()
        self.stopping.set()
        self.point = Path("simulated/Files")
        self.sync = Mock(retrying=False)
        self.sync.finish.side_effect = self.finish
        self.fs = Mock(writable=True)
        self.fs.status.return_value = {"pending": 1}
        self.volume = nfs.Volume(self.fs, True, browse=False)
        self.volume.mount = self.mount
        self.volume._own_mount = self.inspect
        self.volume._command = dict
        self.server = Mock()
        self.server.stop.side_effect = self.stop_server
        self.server.connected.side_effect = self.connected
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        for obj, name, value in [
            (drive, "sidebar", self.sidebar),
            (drive, "_open_private_dir", lambda _: contextlib.nullcontext(-1)),
            (drive, "journal_folder", Mock()),
            (drive, "FileSystem", Mock(return_value=self.fs)),
            (drive, "Volume", Mock(return_value=self.volume)),
            (drive, "Sync", Mock(return_value=self.sync)),
            (drive.os, "getppid", lambda: 42),
            (drive.time, "monotonic", lambda: self.now),
            (drive.time, "sleep", self.sleep),
            (nfs.subprocess, "Popen", self.spawn),
            (nfs, "_mountinfo", Mock(side_effect=AssertionError("unexpected native mount inspection"))),
        ]:
            self.stack.enter_context(patch.object(obj, name, value))

    @contextlib.contextmanager
    def sidebar(self, root):
        self.events.append("lease")
        try:
            yield self.point
        finally:
            self.events.append("release")

    def mount(self, point):
        self.assertEqual(point, self.point)
        self.visible = True
        self.volume._socket = Mock()
        self.volume._source = b"<fixture>:/Astra FS"
        self.volume._server = self.server
        self.volume._thread = Mock(ident=1)
        self.volume._fsid = 101
        self.events.append("mounted")

    def sleep(self, seconds):
        self.assertLess(self.now, 135, "unbounded retry in fixture")
        self.assertNotIn("release", self.events)
        self.assertNotIn("finish", self.events)
        self.now += seconds

    def inspect(self):
        if self.inspect_failures:
            self.inspect_failures -= 1
            self.events.append("inspection failure")
            raise OSError(errno.EIO, "simulated mount table failure")
        return object() if self.visible else None

    def spawn(self, argv):
        self.assertEqual(argv, ("/sbin/umount", b"<fixture>:/Astra FS"))
        self.assertTrue(self.visible)
        self.assertIsNone(self.volume._unmount)
        self.issued.append(self.now)
        if self.spawn_failures:
            self.spawn_failures -= 1
            self.events.append("spawn failure")
            raise OSError(errno.EMFILE, "simulated exhausted descriptors")
        self.events.append("start")
        child = Mock()

        def poll():
            if child.poll.call_count <= 3:
                return None
            if self.busy_once:
                self.busy_once = False
                self.inspect_failures = self.inspect_after_busy
                self.events.append("busy")
                return 1
            if not self.flush_started:
                self.flush_started = True
                self.flushes = 3
            if self.flushes:
                self.flushes -= 1
                self.events.append("flush")
                return None
            self.visible = False
            return 0

        child.poll.side_effect = poll
        return child

    def connected(self):
        if self.visible:
            return True
        if self.flushes:
            self.flushes -= 1
            self.events.append("flush")
            return True
        return False

    def stop_server(self):
        self.assertFalse(self.visible)
        self.assertEqual(self.flushes, 0)
        self.assertIsNone(self.volume._unmount)
        self.assertNotIn("release", self.events)
        self.events.append("stop RPC")

    def finish(self):
        self.assertEqual(self.events[-1], "stop RPC")
        self.events.append("finish")
        return False  # Pending journal must remain a pending exit.

    def serve(self):
        try:
            return drive.serve(None, None, "main", False, self.stopping, self.status.append, 42)
        finally:
            if self.visible:
                self.fail(f"released busy mount before flush and final sync: {self.events}")

    def assert_drained(self):
        self.assertIn("busy", self.events)
        self.assertEqual(self.events.count("flush"), 3)
        self.assertEqual(self.events[-3:], ["stop RPC", "finish", "release"])
        self.sync.finish.assert_called_once()
        self.sync.thread.start.assert_called_once()
        self.server.stop.assert_called_once()
        for previous, current in zip(self.issued, self.issued[1:]):
            self.assertGreaterEqual(current - previous, 1.99, "eject hammering")

    def test_ordinary_busy_then_stalled_eject_drains(self):
        self.assertFalse(self.serve())
        self.assert_drained()
        self.assertTrue(any(state["busy"] for state in self.status))
        self.assertTrue(self.status[-1]["draining"])

    def test_spawn_failure_then_busy_still_serves(self):
        self.spawn_failures = 1
        self.assertFalse(self.serve())
        self.assert_drained()

    def test_repeated_spawn_failure_then_busy_still_serves(self):
        self.spawn_failures = 3
        self.assertFalse(self.serve())
        self.assert_drained()

    def test_mount_table_error_then_busy_still_serves(self):
        self.inspect_failures = 2
        self.assertFalse(self.serve())
        self.assert_drained()

    def test_unknown_result_after_child_exit_keeps_serving(self):
        self.inspect_after_busy = 2
        self.assertFalse(self.serve())
        self.assert_drained()

    def test_successful_umount_with_lingering_socket_finishes(self):
        self.busy_once = False
        self.server.connected.side_effect = lambda: True
        self.assertFalse(self.serve())
        self.assertEqual(self.events[-3:], ["stop RPC", "finish", "release"])
        self.assertEqual(self.events.count("flush"), 3)
        self.server.stop.assert_called_once()

    def test_parent_exit_still_waits_for_busy_volume(self):
        self.stopping.clear()
        self.spawn_failures = 1
        with patch.object(drive.os, "getppid", return_value=77):
            self.assertFalse(self.serve())
        self.assertTrue(self.stopping.is_set())
        self.assert_drained()

    def test_unexpected_status_failure_preserves_service_until_detach(self):
        self.fs.status.side_effect = RuntimeError("fixture status failure")
        with self.assertRaisesRegex(RuntimeError, "fixture status failure"):
            self.serve()
        self.assert_drained()

    def test_failing_final_report_does_not_skip_final_sync(self):
        failure = RuntimeError("fixture status failure")
        self.fs.status.side_effect = [{"pending": 1}, failure, failure]
        with self.assertRaisesRegex(RuntimeError, "fixture status failure"):
            self.serve()
        self.assert_drained()

    def test_default_close_still_reports_busy_and_allows_retry(self):
        self.mount(self.point)
        with self.assertRaises(OSError) as error:
            self.volume.close()
        self.assertEqual(error.exception.errno, errno.EBUSY)
        self.assertTrue(self.visible)
        self.server.stop.assert_not_called()
        self.volume.close()
        self.server.stop.assert_called_once()

    def test_terminal_cleanup_error_not_retried_as_busy(self):
        self.server.stop.side_effect = OSError(errno.EIO, "post-detach error")
        with self.assertRaisesRegex(OSError, "post-detach error"):
            self.serve()
        self.server.stop.assert_called_once()
        self.assertEqual(self.flushes, 0)

    def test_pre_mount_error_fails_promptly(self):
        def not_mounted(point):
            self.volume._socket = Mock()
            self.inspect_failures = 100
            raise OSError(errno.EIO, "cannot mount")

        self.volume.mount = not_mounted
        with self.assertRaises(OSError):
            self.serve()
        self.assertEqual(self.now, 100)
        self.assertEqual(self.issued, [])
        self.sync.thread.start.assert_not_called()

    def test_kernel_owned_mount_during_startup_failure_still_needs_eject(self):
        def failed_after_attach(point):
            # The command failed before mount() stored an fsid, yet its
            # cleanup finds the exact kernel-owned NFS source still live.
            self.mount(point)
            self.volume._point = point
            self.volume._fsid = None
            del self.volume._own_mount
            self.volume.close()  # first cleanup hits simulated EMFILE

        self.volume.mount = failed_after_attach
        self.spawn_failures = 1
        owned = SimpleNamespace(fstype=b"nfs", owner=os.geteuid(), source=b"<fixture>:/Astra FS", fsid=101)
        with (
            patch.object(nfs, "_mountinfo", side_effect=lambda _: owned if self.visible else None),
            self.assertRaisesRegex(OSError, "exhausted descriptors"),
        ):
            self.serve()
        self.sync.thread.start.assert_not_called()
        self.assertEqual(self.events[-3:], ["stop RPC", "finish", "release"])
        self.assertEqual(self.events.count("flush"), 3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
