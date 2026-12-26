import io
import unittest

from PIL import Image

import fakes
import imaging
import v4l2


def strip_dht(data: bytes) -> bytes:
    out = data[:2]
    pos = 2
    for marker, start, length in imaging.segments(data):
        if marker == imaging.SOS:
            return out + data[start:]
        if marker != imaging.DHT:
            out += data[start:start + length]
        pos = start + length
    raise AssertionError("нет SOS")


class Mjpeg(unittest.TestCase):
    def test_default_dht_is_standard_four_tables(self):
        dht = imaging.default_dht()
        tables = {}
        i = 0
        while i < len(dht):
            self.assertEqual(dht[i:i + 2], b"\xff\xc4")
            length = int.from_bytes(dht[i + 2:i + 4], "big")
            body = dht[i + 4:i + 2 + length]
            j = 0
            while j < len(body):
                cls_id = body[j]
                n = sum(body[j + 1:j + 17])
                tables[(cls_id >> 4, cls_id & 15)] = n
                j += 17 + n
            i += 2 + length
        # приложение K: DC — по 12 символов, AC — по 162
        self.assertEqual(tables, {(0, 0): 12, (0, 1): 12, (1, 0): 162, (1, 1): 162})

    def test_decode_frame_without_huffman_tables(self):
        src = fakes.jpeg(160, 120, (200, 30, 30))
        bare = strip_dht(src)
        self.assertNotIn(imaging.DHT, [m for m, _, _ in imaging.segments(bare)])
        img = imaging.decode_mjpeg(bare)
        self.assertEqual(img.size, (160, 120))
        r, g, b = img.getpixel((80, 60))
        self.assertGreater(r, 170)
        self.assertLess(g, 70)

    def test_with_dht_keeps_complete_jpeg(self):
        src = fakes.jpeg(32, 32)
        self.assertIs(imaging.with_dht(src), src)

    def test_broken(self):
        for bad in (b"", b"not a jpeg", b"\xff\xd8\x00\x00", fakes.jpeg(64, 64)[:100]):
            with self.assertRaises(Exception):
                imaging.decode_mjpeg(bad)

    def test_convert_dispatch(self):
        img = imaging.convert(fakes.jpeg(40, 30), v4l2.Format(v4l2.MJPG, 40, 30, 0, 0))
        self.assertEqual(img.mode, "RGB")
        with self.assertRaises(ValueError):
            imaging.convert(b"x", v4l2.Format(v4l2.fourcc("H264"), 4, 4, 0, 0))


class Yuyv(unittest.TestCase):
    def test_colors(self):
        w, h = 8, 4
        white = bytes([235, 128, 235, 128]) * (w * h // 2)
        img = imaging.decode_yuyv(white, w, h)
        self.assertEqual(img.size, (w, h))
        self.assertTrue(all(c > 220 for c in img.getpixel((3, 2))))
        blue = bytes([41, 240, 41, 110]) * (w * h // 2)
        r, g, b = imaging.decode_yuyv(blue, w, h).getpixel((1, 1))
        self.assertGreater(b, 200)
        self.assertLess(r, 40)

    def test_padded_rows(self):
        w, h, bpl = 4, 3, 12                     # 8 байт пикселей + 4 байта мусора в строке
        row = bytes([235, 128, 235, 128]) * 2 + b"\x00\x00\x00\x00"
        img = imaging.decode_yuyv(row * h, w, h, bpl)
        self.assertTrue(all(c > 220 for c in img.getpixel((3, 2))))

    def test_short(self):
        with self.assertRaises(ValueError):
            imaging.decode_yuyv(b"\x10" * 10, 8, 8)


class Resize(unittest.TestCase):
    def test_shrink(self):
        self.assertEqual(imaging.shrink(Image.new("RGB", (1280, 720)), 640).size, (640, 360))
        self.assertEqual(imaging.shrink(Image.new("RGB", (480, 640)), 320).size, (240, 320))
        small = Image.new("RGB", (320, 240))
        self.assertIs(imaging.shrink(small, 640), small)

    def test_brightness(self):
        self.assertLess(imaging.brightness(Image.new("RGB", (8, 8), (5, 5, 5))), 10)
        self.assertGreater(imaging.brightness(Image.new("RGB", (8, 8), (200, 200, 200))), 190)


if __name__ == "__main__":
    unittest.main()
