"""Заглушки для тестов: поддельная камера (ведёт себя как v4l2.Device) и часы."""

from __future__ import annotations

import errno
import io
import itertools

from PIL import Image

import v4l2


class Clock:
    def __init__(self, t: float = 1000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


def jpeg(w: int = 1280, h: int = 720, color=(120, 140, 160)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, "JPEG", quality=80)
    return buf.getvalue()


class World:
    """Состояние «железа», общее для всех открытий поддельной камеры."""

    def __init__(self, frames=None, *, fps: float = 30.0, clock: Clock | None = None):
        self.clock = clock or Clock()
        self.fps = fps
        self.source = iter(frames) if frames is not None else itertools.repeat((jpeg(), 0))
        self.formats = [v4l2.MJPG, v4l2.YUYV]
        self.sizes = [(640, 360), (640, 480), (320, 240), (1280, 720)]
        self.caps = {}                         # путь → device_caps
        self.open_errors = {}                  # путь → errno
        self.busy = False
        self.dq_error = None                   # errno, который бросит DQBUF
        self.buf_len = 512 * 1024
        # журнал вызовов
        self.opened, self.closed, self.failed_opens = [], 0, 0
        self.reqbufs, self.stream_calls = [], []
        self.mapped = self.unmapped = 0
        self.dequeued = 0
        self.set_formats = []

    def opener(self, path: str) -> "FakeCam":
        return FakeCam(self, path)

    @property
    def open_handles(self) -> int:
        return len(self.opened) - self.closed - self.failed_opens


class FakeCam:
    def __init__(self, world: World, path: str):
        world.opened.append(path)
        if path in world.open_errors:
            world.failed_opens += 1
            code = world.open_errors[path]
            raise OSError(code, errno.errorcode.get(code, "err"))
        self.w = world
        self.path = path
        self.fd = 3
        self.queued: list[int] = []
        self.regions: dict[int, bytearray] = {}
        self.fmt = v4l2.Format(v4l2.MJPG, 640, 360, 0, 0)

    def querycap(self) -> dict:
        dc = self.w.caps.get(self.path, v4l2.CAP_VIDEO_CAPTURE | v4l2.CAP_STREAMING)
        return {"driver": "fake", "card": "Fake Cam", "caps": dc, "device_caps": dc}

    def enum_formats(self):
        return list(self.w.formats)

    def enum_sizes(self, pixfmt):
        return list(self.w.sizes)

    def get_format(self):
        return self.fmt

    def set_format(self, pixfmt, width, height):
        if self.w.busy:
            raise OSError(errno.EBUSY, "busy")
        self.w.set_formats.append((pixfmt, width, height))
        bpl = width * 2 if pixfmt == v4l2.YUYV else 0
        self.fmt = v4l2.Format(pixfmt, width, height, bpl, max(bpl * height, 1))
        return self.fmt

    def request_buffers(self, count):
        self.w.reqbufs.append(count)
        if self.w.busy:
            raise OSError(errno.EBUSY, "busy")
        return count

    def query_buffer(self, index):
        return index * 4096, self.w.buf_len

    def map(self, offset, length):
        region = bytearray(length)
        self.regions[offset // 4096] = region
        self.w.mapped += 1
        return region

    def unmap(self, region):
        self.w.unmapped += 1

    def qbuf(self, index):
        self.queued.append(index)

    def stream(self, on):
        self.w.stream_calls.append(on)

    def wait(self, timeout):
        if self.w.dq_error is not None:
            return True
        try:
            self._next = next(self.w.source)
        except StopIteration:
            self.w.clock.t += timeout
            return False
        return True

    def dqbuf(self):
        if self.w.dq_error is not None:
            raise OSError(self.w.dq_error, "dq")
        data, flags = self._next
        self.w.clock.t += 1 / self.w.fps
        self.w.dequeued += 1
        index = self.queued.pop(0)
        region = self.regions[index]
        region[:len(data)] = data
        return index, len(data), flags

    def close(self):
        self.w.closed += 1
