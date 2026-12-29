"""Opt-in grouping of simultaneous SYNCs on one local layer worker."""

import errno
import threading
from copy import copy

if __package__:
    from .layer_client import Layer
else:
    from layer_client import Layer


class _Barrier:
    error = None

    def check(self):
        if self.error is not None:
            raise copy(self.error)


class GroupLayer(Layer):
    """Share an in-flight barrier, never a cached acknowledgement.

    The first sync caller closes admission and drains already admitted writes.
    Layer's pipe lock orders their bytes. Followers wait for this particular
    barrier, even if another generation starts before they wake up.
    """

    def __init__(self, binary, root, readonly=False):
        self._state = threading.Condition()
        self._writes = 0
        self._barrier = None
        self._stopping = False
        super().__init__(binary, root, readonly)

    def write(self, ident, offset, data):
        with self._state:
            while self._barrier is not None:
                self._state.wait()
            if self._stopping:
                raise OSError(errno.EBADF, "closed layer client")
            self._writes += 1
        try:
            return super().write(ident, offset, data)
        finally:
            with self._state:
                self._writes -= 1
                if not self._writes and (self._barrier or self._stopping):
                    self._state.notify_all()

    def sync(self):
        with self._state:
            current = self._barrier
            if current is not None:
                while self._barrier is current:
                    self._state.wait()
                return current.check()
            if self._stopping:
                raise OSError(errno.EBADF, "closed layer client")
            self._barrier = current = _Barrier()
        try:
            with self._state:
                while self._writes:
                    self._state.wait()
            super().sync()
        except BaseException as error:
            current.error = error
            # Layer already aborts failed exchanges. Also abort an interrupted
            # drain before the exchange, so a later STOP cannot commit it.
            with self._lock:
                if not self._closed:
                    self._dispose()
            raise
        finally:
            with self._state:
                self._barrier = None
                self._state.notify_all()

    def close(self):
        with self._state:
            self._stopping = True
            current = self._barrier
            while self._writes or self._barrier is not None:
                self._state.wait()
            if current is not None:
                current.check()
            super().close()
