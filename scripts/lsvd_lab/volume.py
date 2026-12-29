"""Minimal ctypes binding to the pinned LSVD C interface used by the lab."""

import ctypes as C
import os


def checked(code):
    if code:
        raise OSError(f"LSVD returned {code}")


class Volume:
    """One process per open. The upstream implementation uses global caches."""

    def __init__(self, library, store, cache, *, size=None):
        cache.mkdir(mode=0o700)
        os.environ.update(
            LSVD_BACKEND="file", LSVD_WCACHE_DIR=str(cache),
            LSVD_RCACHE_DIR=str(cache), LSVD_CACHE_SIZE="32M", LSVD_WLOG_SIZE="128M",
        )
        self.lib = C.CDLL(str(library))
        pointer, integer = C.c_void_p, C.c_uint64
        self.lib.rbd_create.argtypes = [pointer, C.c_char_p, integer, pointer]
        self.lib.rbd_open.argtypes = [pointer, C.c_char_p, C.POINTER(pointer), pointer]
        self.lib.rbd_read.argtypes = [pointer, integer, C.c_size_t, pointer]
        self.lib.rbd_write.argtypes = [pointer, integer, C.c_size_t, pointer]
        self.lib.rbd_flush.argtypes = self.lib.rbd_close.argtypes = [pointer]
        self.image = pointer()
        name = os.fsencode(store / "volume")
        if size is not None:
            # This revision returns the file backend superblock write length.
            if self.lib.rbd_create(None, name, size, None) != 4096:
                raise OSError("invalid LSVD superblock write")
        checked(self.lib.rbd_open(None, name, C.byref(self.image), None))

    @staticmethod
    def aligned(offset, size):
        if offset < 0 or size <= 0 or offset % 512 or size % 512:
            raise ValueError("the LSVD trace requires complete sectors")

    def read(self, offset, size):
        self.aligned(offset, size)
        buffer = C.create_string_buffer(size)
        checked(self.lib.rbd_read(self.image, offset, size, buffer))
        return buffer.raw

    def write(self, offset, data):
        self.aligned(offset, len(data))
        checked(self.lib.rbd_write(self.image, offset, len(data), data))
        return len(data)

    def flush(self):
        checked(self.lib.rbd_flush(self.image))

    def close(self):
        checked(self.lib.rbd_close(self.image))
