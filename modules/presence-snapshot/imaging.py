"""Кадры камеры → картинки Pillow: MJPEG (в том числе без таблиц Хаффмана) и YUYV 4:2:2."""

from __future__ import annotations

import functools
import io

from PIL import Image, ImageStat

import v4l2

SOI, SOS, DHT = 0xD8, 0xDA, 0xC4


def segments(data: bytes):
    """Маркеры JPEG до начала скана: (маркер, начало, полная длина сегмента)."""
    if data[:2] != b"\xff\xd8":
        raise ValueError("не JPEG")
    i = 2
    while i + 4 <= len(data):
        if data[i] != 0xFF:
            raise ValueError("битый заголовок JPEG")
        marker = data[i + 1]
        if marker == 0xFF:                      # байты-заполнители
            i += 1
            continue
        if marker == SOS:
            yield marker, i, 0
            return
        length = int.from_bytes(data[i + 2:i + 4], "big")
        if length < 2:
            raise ValueError("битый сегмент JPEG")
        yield marker, i, 2 + length
        i += 2 + length


@functools.cache
def default_dht() -> bytes:
    """Стандартные таблицы Хаффмана (JPEG, приложение K) — их подразумевают MJPEG-камеры,
    которые таблиц не присылают. Берём из кодировщика Pillow (libjpeg без optimize пишет
    именно их), а не переписываем 400 байт руками."""
    buf = io.BytesIO()
    Image.new("RGB", (16, 16), (200, 80, 40)).save(buf, "JPEG", quality=75, optimize=False)
    data = buf.getvalue()
    return b"".join(data[s:s + n] for m, s, n in segments(data) if m == DHT)


def with_dht(data: bytes) -> bytes:
    if any(m == DHT for m, _, _ in segments(data)):
        return data
    return data[:2] + default_dht() + data[2:]


def decode_mjpeg(data: bytes) -> Image.Image:
    img = Image.open(io.BytesIO(with_dht(data)), formats=["JPEG"])
    img.load()                                   # битый кадр падает здесь, а не позже
    return img.convert("RGB")


def decode_yuyv(data: bytes, width: int, height: int, bytesperline: int = 0) -> Image.Image:
    row = width * 2
    bpl = bytesperline if bytesperline >= row else row
    if len(data) < bpl * (height - 1) + row:
        raise ValueError("короткий кадр YUYV")
    if bpl != row:
        data = b"".join(data[r * bpl:r * bpl + row] for r in range(height))
    else:
        data = data[:row * height]
    y = Image.frombytes("L", (width, height), data[0::2])
    u = Image.frombytes("L", (width // 2, height), data[1::4]).resize((width, height))
    v = Image.frombytes("L", (width // 2, height), data[3::4]).resize((width, height))
    return Image.merge("YCbCr", (y, u, v)).convert("RGB")


def convert(data: bytes, fmt: v4l2.Format) -> Image.Image:
    if fmt.pixfmt in (v4l2.MJPG, v4l2.JPEG):
        return decode_mjpeg(data)
    if fmt.pixfmt == v4l2.YUYV:
        return decode_yuyv(data, fmt.width, fmt.height, fmt.bytesperline)
    raise ValueError(f"формат {v4l2.fourcc_str(fmt.pixfmt)} не поддерживается")


def shrink(img: Image.Image, max_side: int) -> Image.Image:
    w, h = img.size
    if max(w, h) <= max_side:
        return img
    k = max_side / max(w, h)
    return img.resize((max(1, round(w * k)), max(1, round(h * k))), Image.Resampling.LANCZOS)


def brightness(img: Image.Image) -> float:
    """Средняя яркость 0–255."""
    return ImageStat.Stat(img.convert("L")).mean[0]
