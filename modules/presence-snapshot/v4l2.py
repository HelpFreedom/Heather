"""Веб-камера через V4L2 напрямую: ioctl + mmap, без ffmpeg и других программ.

Один снимок (capture):
  QUERYCAP → выбор формата (MJPG, иначе YUYV) и размера → S_FMT → REQBUFS(4, mmap) →
  QUERYBUF/mmap/QBUF → STREAMON → первые кадры сбрасываются (автоэкспозиция) →
  нужные кадры копируются → STREAMOFF → munmap → REQBUFS(0) → close.
Камера закрывается всегда, в том числе при ошибке (finally).

Проба занятости (probe) не включает поток и не зажигает светодиод: open → QUERYCAP →
REQBUFS(0). Драйвер (uvcvideo, vb2) отвечает EBUSY, если камерой уже владеет другая
программа (видеозвонок), и тогда мы ничего не трогаем.

Размеры структур и номера ioctl — для Linux x86_64/aarch64 (LP64), сверены с
<linux/videodev2.h> (см. test_v4l2.py).
"""

from __future__ import annotations

import errno
import fcntl
import mmap
import os
import select
import stat
import struct
import time
from dataclasses import dataclass
from pathlib import Path

# ---------------------------------------------------------------- константы ядра


def _ioc(direction: int, nr: int, size: int) -> int:
    return (direction << 30) | (size << 16) | (ord("V") << 8) | nr


_W, _R = 1, 2
CAPABILITY_SIZE = 104
FMTDESC_SIZE = 64
FORMAT_SIZE = 208
REQBUFS_SIZE = 20
BUFFER_SIZE = 88
FRMSIZE_SIZE = 44

VIDIOC_QUERYCAP = _ioc(_R, 0, CAPABILITY_SIZE)
VIDIOC_ENUM_FMT = _ioc(_R | _W, 2, FMTDESC_SIZE)
VIDIOC_G_FMT = _ioc(_R | _W, 4, FORMAT_SIZE)
VIDIOC_S_FMT = _ioc(_R | _W, 5, FORMAT_SIZE)
VIDIOC_REQBUFS = _ioc(_R | _W, 8, REQBUFS_SIZE)
VIDIOC_QUERYBUF = _ioc(_R | _W, 9, BUFFER_SIZE)
VIDIOC_QBUF = _ioc(_R | _W, 15, BUFFER_SIZE)
VIDIOC_DQBUF = _ioc(_R | _W, 17, BUFFER_SIZE)
VIDIOC_STREAMON = _ioc(_W, 18, 4)
VIDIOC_STREAMOFF = _ioc(_W, 19, 4)
VIDIOC_ENUM_FRAMESIZES = _ioc(_R | _W, 74, FRMSIZE_SIZE)

CAP_VIDEO_CAPTURE = 0x00000001
CAP_STREAMING = 0x04000000
CAP_DEVICE_CAPS = 0x80000000
BUF_TYPE_VIDEO_CAPTURE = 1
MEMORY_MMAP = 1
BUF_FLAG_ERROR = 0x40
FRMSIZE_DISCRETE = 1


def fourcc(code: str) -> int:
    return int.from_bytes(code.encode("ascii"), "little")


def fourcc_str(value: int) -> str:
    return value.to_bytes(4, "little").decode("ascii", "replace")


MJPG = fourcc("MJPG")
JPEG = fourcc("JPEG")
YUYV = fourcc("YUYV")
SUPPORTED = (MJPG, JPEG, YUYV)          # по порядку предпочтения

# ---------------------------------------------------------------- ошибки


class CameraError(Exception):
    """kind: missing | denied | busy | unsupported | timeout | io."""

    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind
        self.message = message


_BUSY = {errno.EBUSY}
_MISSING = {errno.ENOENT, errno.ENODEV, errno.ENXIO}
_DENIED = {errno.EACCES, errno.EPERM}


def classify(exc: OSError, what: str) -> CameraError:
    if exc.errno in _BUSY:
        return CameraError("busy", "камера занята другой программой (видеозвонок, запись?)")
    if exc.errno in _MISSING:
        return CameraError("missing", "камера пропала или не подключена")
    if exc.errno in _DENIED:
        return CameraError("denied", "нет доступа к камере (нужна группа video)")
    return CameraError("io", f"сбой камеры на шаге {what}: {errno.errorcode.get(exc.errno or 0, exc.errno)}")


# ---------------------------------------------------------------- устройство


@dataclass
class Format:
    pixfmt: int
    width: int
    height: int
    bytesperline: int
    sizeimage: int


class Device:
    """Тонкая обёртка над узлом /dev/videoN. Все методы бросают OSError как есть."""

    def __init__(self, path: str):
        self.path = path
        self.fd = os.open(path, os.O_RDWR | os.O_NONBLOCK | os.O_CLOEXEC)

    # --- служебное
    def _ioctl(self, request: int, buf: bytearray) -> bytearray:
        for _ in range(10):
            try:
                fcntl.ioctl(self.fd, request, buf, True)
                return buf
            except InterruptedError:
                continue
        fcntl.ioctl(self.fd, request, buf, True)
        return buf

    def close(self) -> None:
        if self.fd >= 0:
            fd, self.fd = self.fd, -1
            os.close(fd)

    # --- запросы
    def querycap(self) -> dict:
        buf = self._ioctl(VIDIOC_QUERYCAP, bytearray(CAPABILITY_SIZE))
        driver, card, bus, version, caps, dcaps = struct.unpack_from("=16s32s32sIII", buf)
        return {"driver": driver.split(b"\0")[0].decode("utf-8", "replace"),
                "card": card.split(b"\0")[0].decode("utf-8", "replace"),
                "caps": caps, "device_caps": dcaps if caps & CAP_DEVICE_CAPS else caps}

    def enum_formats(self) -> list[int]:
        out = []
        for index in range(64):
            buf = bytearray(FMTDESC_SIZE)
            struct.pack_into("=II", buf, 0, index, BUF_TYPE_VIDEO_CAPTURE)
            try:
                self._ioctl(VIDIOC_ENUM_FMT, buf)
            except OSError as e:
                if e.errno == errno.EINVAL:
                    break
                raise
            out.append(struct.unpack_from("=I", buf, 44)[0])
        return out

    def enum_sizes(self, pixfmt: int) -> list[tuple[int, int]]:
        out = []
        for index in range(64):
            buf = bytearray(FRMSIZE_SIZE)
            struct.pack_into("=II", buf, 0, index, pixfmt)
            try:
                self._ioctl(VIDIOC_ENUM_FRAMESIZES, buf)
            except OSError as e:
                if e.errno == errno.EINVAL:
                    break
                raise
            kind = struct.unpack_from("=I", buf, 8)[0]
            if kind == FRMSIZE_DISCRETE:
                out.append(struct.unpack_from("=II", buf, 12))
            else:                       # непрерывный/ступенчатый: крайние размеры
                min_w, max_w, _, min_h, max_h, _ = struct.unpack_from("=6I", buf, 12)
                out += [(min_w, min_h), (max_w, max_h)]
                break
        return out

    @staticmethod
    def _parse_format(buf: bytearray) -> Format:
        w, h, pix, _field, bpl, size = struct.unpack_from("=6I", buf, 8)
        return Format(pix, w, h, bpl, size)

    def get_format(self) -> Format:
        buf = bytearray(FORMAT_SIZE)
        struct.pack_into("=I", buf, 0, BUF_TYPE_VIDEO_CAPTURE)
        return self._parse_format(self._ioctl(VIDIOC_G_FMT, buf))

    def set_format(self, pixfmt: int, width: int, height: int) -> Format:
        buf = bytearray(FORMAT_SIZE)
        struct.pack_into("=I", buf, 0, BUF_TYPE_VIDEO_CAPTURE)
        struct.pack_into("=III", buf, 8, width, height, pixfmt)   # field = ANY (0)
        return self._parse_format(self._ioctl(VIDIOC_S_FMT, buf))

    def request_buffers(self, count: int) -> int:
        buf = bytearray(REQBUFS_SIZE)
        struct.pack_into("=III", buf, 0, count, BUF_TYPE_VIDEO_CAPTURE, MEMORY_MMAP)
        return struct.unpack_from("=I", self._ioctl(VIDIOC_REQBUFS, buf), 0)[0]

    @staticmethod
    def _buffer(index: int) -> bytearray:
        buf = bytearray(BUFFER_SIZE)
        struct.pack_into("=II", buf, 0, index, BUF_TYPE_VIDEO_CAPTURE)
        struct.pack_into("=I", buf, 60, MEMORY_MMAP)
        return buf

    def query_buffer(self, index: int) -> tuple[int, int]:
        buf = self._ioctl(VIDIOC_QUERYBUF, self._buffer(index))
        return struct.unpack_from("=I", buf, 64)[0], struct.unpack_from("=I", buf, 72)[0]

    def map(self, offset: int, length: int):
        return mmap.mmap(self.fd, length, mmap.MAP_SHARED, mmap.PROT_READ | mmap.PROT_WRITE,
                         offset=offset)

    @staticmethod
    def unmap(region) -> None:
        region.close()

    def qbuf(self, index: int) -> None:
        self._ioctl(VIDIOC_QBUF, self._buffer(index))

    def dqbuf(self) -> tuple[int, int, int] | None:
        """(индекс, байт в кадре, флаги) или None, если кадра пока нет."""
        try:
            buf = self._ioctl(VIDIOC_DQBUF, self._buffer(0))
        except BlockingIOError:
            return None
        index, _type, used, flags = struct.unpack_from("=IIII", buf, 0)
        return index, used, flags

    def stream(self, on: bool) -> None:
        self._ioctl(VIDIOC_STREAMON if on else VIDIOC_STREAMOFF,
                    bytearray(struct.pack("=I", BUF_TYPE_VIDEO_CAPTURE)))

    def wait(self, timeout: float) -> bool:
        try:
            ready, _, _ = select.select([self.fd], [], [], max(0.0, timeout))
        except InterruptedError:
            return False
        return bool(ready)


# ---------------------------------------------------------------- поиск камеры

SYSFS = Path("/sys/class/video4linux")


def device_name(path: str, sysfs: Path = SYSFS) -> str:
    try:
        node = Path(os.path.realpath(path)).name
        return (sysfs / node / "name").read_text(encoding="utf-8", errors="replace").strip()[:80]
    except OSError:
        return ""


def list_nodes(dev_dir: str = "/dev") -> list[str]:
    def num(name: str) -> int:
        tail = name[5:]
        return int(tail) if tail.isdigit() else 1 << 30
    try:
        names = [n for n in os.listdir(dev_dir) if n.startswith("video") and n[5:].isdigit()]
    except OSError:
        return []
    return [os.path.join(dev_dir, n) for n in sorted(names, key=num)]


def is_capture(caps: dict) -> bool:
    dc = caps.get("device_caps", 0)
    return bool(dc & CAP_VIDEO_CAPTURE) and bool(dc & CAP_STREAMING)


def valid_device_path(path: str) -> bool:
    """Только символьные устройства video (защита от «device»: "/home/..." в config.json)."""
    real = os.path.realpath(path)
    if not (real.startswith("/dev/video") and real[10:].isdigit()):
        return False
    try:
        return stat.S_ISCHR(os.stat(real).st_mode)
    except OSError:
        return False


def find_camera(setting: str, opener=Device, nodes=list_nodes, validate=valid_device_path) -> str:
    """Путь к камере: из config.json ("/dev/videoN", "/dev/v4l/by-id/…") или "auto" — первый
    узел с захватом видео. Бросает CameraError."""
    if setting and setting != "auto":
        if not validate(setting):
            if not os.path.exists(setting):
                raise CameraError("missing", f"камеры {setting} нет (проверь device в config.json)")
            raise CameraError("unsupported", f"{setting} — не видеоустройство (config.json)")
        return setting
    denied = False
    for path in nodes():
        try:
            dev = opener(path)
        except OSError as e:
            denied = denied or e.errno in _DENIED
            continue
        try:
            if is_capture(dev.querycap()):
                return path
        except OSError:
            pass
        finally:
            dev.close()
    if denied:
        raise CameraError("denied", "нет доступа к камере (нужна группа video)")
    raise CameraError("missing", "веб-камера не найдена")


def holders(path: str, proc: str = "/proc") -> list[str]:
    """Имена своих процессов, у которых открыт этот узел (чужие /proc закрыты — и не нужны)."""
    target = os.path.realpath(path)
    me = str(os.getpid())
    found: set[str] = set()
    try:
        pids = [p for p in os.listdir(proc) if p.isdigit() and p != me]
    except OSError:
        return []
    for pid in pids:
        fd_dir = os.path.join(proc, pid, "fd")
        try:
            fds = os.listdir(fd_dir)
        except OSError:
            continue
        for fd in fds:
            try:
                if os.readlink(os.path.join(fd_dir, fd)) == target:
                    with open(os.path.join(proc, pid, "comm"), encoding="utf-8", errors="replace") as f:
                        found.add(f.read().strip()[:32])
                    break
            except OSError:
                continue
    return sorted(found)


# ---------------------------------------------------------------- проба и съёмка


def probe(path: str, opener=Device) -> str:
    """'free' | 'busy' | 'missing' | 'denied' | 'unsupported' | 'io' — без включения потока."""
    try:
        dev = opener(path)
    except OSError as e:
        return classify(e, "open").kind
    try:
        if not is_capture(dev.querycap()):
            return "unsupported"
        dev.request_buffers(0)
        return "free"
    except OSError as e:
        return classify(e, "probe").kind
    finally:
        dev.close()


def pick_format(formats: list[int]) -> int | None:
    for f in SUPPORTED:
        if f in formats:
            return f
    return None


def pick_size(sizes: list[tuple[int, int]], target: int) -> tuple[int, int] | None:
    """Самый маленький размер, длинная сторона которого не меньше target (при равенстве —
    с большей площадью, 640×480 лучше 640×360); если таких нет — самый большой."""
    sizes = [s for s in sizes if s[0] > 0 and s[1] > 0]
    if not sizes:
        return None
    big = [s for s in sizes if max(s) >= target]
    if big:
        return min(big, key=lambda s: (max(s), -s[0] * s[1]))
    return max(sizes, key=lambda s: s[0] * s[1])


@dataclass
class Shot:
    """Принятый кадр: decode() уже прошёл, image — результат конвертера."""
    image: object
    fmt: Format


def capture(path: str, *, target: int, count: int, interval: float, warmup_frames: int,
            warmup_sec: float, timeout: float, convert, opener=Device,
            clock=time.monotonic) -> list[Shot]:
    """Открыть камеру, снять count кадров с паузой interval, закрыть. convert(bytes, Format)
    → картинка или исключение (битый кадр пропускается). Бросает CameraError."""
    try:
        dev = opener(path)
    except OSError as e:
        raise classify(e, "open") from None
    try:
        return _capture_open(dev, target=target, count=count, interval=interval,
                             warmup_frames=warmup_frames, warmup_sec=warmup_sec,
                             timeout=timeout, convert=convert, clock=clock)
    finally:
        try:
            dev.close()
        except OSError:
            pass


def _capture_open(dev, *, target, count, interval, warmup_frames, warmup_sec, timeout,
                  convert, clock) -> list[Shot]:
    step = "querycap"
    try:
        if not is_capture(dev.querycap()):
            raise CameraError("unsupported", "это устройство не снимает видео")
        step = "format"
        pixfmt = pick_format(dev.enum_formats())
        if pixfmt is None:
            raise CameraError("unsupported", "камера не отдаёт MJPG или YUYV")
        size = pick_size(dev.enum_sizes(pixfmt), target)
        if size is None:
            cur = dev.get_format()
            size = (cur.width, cur.height)
        fmt = dev.set_format(pixfmt, *size)
        if fmt.pixfmt not in SUPPORTED or fmt.width <= 0 or fmt.height <= 0:
            raise CameraError("unsupported", f"камера выбрала формат {fourcc_str(fmt.pixfmt)}")
        step = "buffers"
        n = dev.request_buffers(4)
        if n < 1:
            raise CameraError("io", "камера не дала буферов")
    except OSError as e:
        raise classify(e, step) from None

    regions: list = []
    streaming = False
    try:
        try:
            for i in range(n):
                offset, length = dev.query_buffer(i)
                regions.append(dev.map(offset, length))
                dev.qbuf(i)
            step = "streamon"
            dev.stream(True)
            streaming = True
            return _grab(dev, regions, fmt, count=count, interval=interval,
                         warmup_frames=warmup_frames, warmup_sec=warmup_sec,
                         timeout=timeout, convert=convert, clock=clock)
        except OSError as e:
            raise classify(e, step if not streaming else "кадр") from None
    finally:
        if streaming:
            try:
                dev.stream(False)
            except OSError:
                pass
        for region in regions:
            try:
                dev.unmap(region)
            except (OSError, ValueError, BufferError):
                pass
        try:
            dev.request_buffers(0)
        except OSError:
            pass


def _grab(dev, regions, fmt: Format, *, count, interval, warmup_frames, warmup_sec, timeout,
          convert, clock) -> list[Shot]:
    start = clock()
    deadline = start + timeout
    seen = bad = 0
    next_at = None
    shots: list[Shot] = []
    while len(shots) < count:
        left = deadline - clock()
        if left <= 0:
            if shots:
                return shots
            raise CameraError("timeout", "камера не прислала кадр вовремя")
        if not dev.wait(min(left, 2.0)):
            continue
        got = dev.dqbuf()
        if got is None:
            continue
        index, used, flags = got
        try:
            seen += 1
            now = clock()
            if seen <= warmup_frames or now - start < warmup_sec:
                continue
            if next_at is not None and now < next_at:
                continue
            if flags & BUF_FLAG_ERROR or used <= 0 or index >= len(regions):
                bad += 1
            else:
                data = bytes(regions[index][:used])
                try:
                    shots.append(Shot(convert(data, fmt), fmt))
                    next_at = now + interval
                except Exception:  # noqa: BLE001 — битый кадр (MJPEG бывает обрезан)
                    bad += 1
            if bad > 30:
                raise CameraError("io", "камера шлёт только битые кадры")
        finally:
            dev.qbuf(index)
    return shots
