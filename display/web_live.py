"""Read a preview from the recorder's published 640x360 BGRA ring."""
import ctypes as c
import io
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path

from PIL import Image


@lru_cache(maxsize=1)
def library():
    lib = c.CDLL(str(Path(__file__).with_name("terminal.so")))
    ptr = c.c_void_p
    lib.krtsp_frame_attach.argtypes = [c.POINTER(ptr), c.c_char_p]
    lib.krtsp_frame_attach.restype = c.c_bool
    lib.krtsp_frame_size.argtypes = [ptr]
    lib.krtsp_frame_size.restype = c.c_size_t
    lib.krtsp_frame_borrow.argtypes = [ptr, c.POINTER(c.c_uint64), c.POINTER(c.c_int)]
    lib.krtsp_frame_borrow.restype = ptr
    lib.krtsp_frame_release.argtypes = lib.krtsp_frame_free.argtypes = [ptr]
    return lib


@contextmanager
def reader(camera):
    lib = library()
    ring = c.c_void_p()
    if not lib.krtsp_frame_attach(c.byref(ring), ("kilix-nvr." + camera).encode()):
        raise FileNotFoundError("Camera offline")
    try:
        size = 640 * 360 * 4
        if lib.krtsp_frame_size(ring) != size:
            raise ValueError("Unsupported frame dimensions")

        def jpeg():
            age = c.c_int()
            pixels = lib.krtsp_frame_borrow(ring, None, c.byref(age))
            if not pixels:
                raise FileNotFoundError("Waiting for frames")
            try:
                if age.value > 10000:
                    raise FileNotFoundError("Camera offline")
                data = c.string_at(pixels, size)
            finally:
                lib.krtsp_frame_release(ring)
            image = Image.frombytes("RGB", (640, 360), data, "raw", "BGRX")
            out = io.BytesIO()
            image.save(out, "JPEG")
            return out.getvalue()

        yield jpeg
    finally:
        lib.krtsp_frame_free(ring)
