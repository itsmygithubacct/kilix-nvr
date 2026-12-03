"""Read a preview from the recorder's published 640x360 BGRA ring."""
import ctypes as c
import io
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path

from PIL import Image


@lru_cache(maxsize=1)
def library():
    # The wall's ring reader: it names the ring exactly as the recorder
    # publishes it, so the two cannot disagree.
    lib = c.CDLL(str(Path(__file__).with_name("frames.so")))
    lib.frames_open.argtypes = [c.c_char_p]
    lib.frames_open.restype = c.c_void_p
    lib.frames_read.argtypes = [c.c_void_p, c.c_char_p, c.c_size_t,
                                c.POINTER(c.c_ulonglong)]
    lib.frames_read.restype = c.c_int
    lib.frames_close.argtypes = [c.c_void_p]
    return lib


@contextmanager
def reader(camera):
    lib = library()
    ring = lib.frames_open(camera.encode())
    if not ring:
        raise FileNotFoundError("Camera offline")
    try:
        size = 640 * 360 * 4
        buffer = c.create_string_buffer(size)

        def jpeg():
            age = lib.frames_read(ring, buffer, size, None)
            if age < 0:
                raise FileNotFoundError("Waiting for frames")
            if age > 10000:
                raise FileNotFoundError("Camera offline")
            image = Image.frombytes("RGB", (640, 360), buffer.raw, "raw", "BGRX")
            out = io.BytesIO()
            image.save(out, "JPEG")
            return out.getvalue()

        yield jpeg
    finally:
        lib.frames_close(ring)
