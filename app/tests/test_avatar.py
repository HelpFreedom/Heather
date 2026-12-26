"""Маленький портрет для кружков интерфейса: заранее уменьшен хорошим фильтром."""

import base64
import io
import tempfile
import unittest
from pathlib import Path

from PIL import Image

from heather import avatar


def decode(uri: str) -> Image.Image:
    head, b64 = uri.split(",", 1)
    assert head == "data:image/jpeg;base64", head
    return Image.open(io.BytesIO(base64.b64decode(b64)))


class AvatarTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.src = Path(self.tmp.name) / "portrait.jpg"
        Image.new("RGB", (640, 640), (120, 30, 30)).save(self.src, "JPEG")
        avatar._cache.clear()

    def tearDown(self):
        self.tmp.cleanup()

    def test_sizes_are_exact_multiples_of_the_circles(self):
        for factor in (2, 4):
            u = avatar.uris(self.src, factor)
            self.assertEqual(set(u), {"s", "m", "l"})
            for k, px in avatar.SIZES.items():
                self.assertEqual(decode(u[k]).size, (px * factor, px * factor))

    def test_never_upscales_a_small_portrait(self):
        Image.new("RGB", (100, 100), (0, 0, 0)).save(self.src, "JPEG")
        side = decode(avatar.uris(self.src, 4)["l"]).size[0]
        self.assertEqual(side, int(100 * avatar.CROP))

    def test_crop_is_square_inside_the_picture(self):
        for size in ((640, 640), (400, 900), (900, 400)):
            sq = avatar.face(Image.new("RGB", size))
            self.assertEqual(sq.size[0], sq.size[1])
            self.assertEqual(sq.size[0], int(min(size) * avatar.CROP))

    def test_missing_or_broken_portrait_gives_nothing(self):
        self.assertEqual(avatar.uris(Path(self.tmp.name) / "нет.jpg"), {})
        self.src.write_bytes(b"not an image")
        self.assertEqual(avatar.uris(self.src), {})

    def test_cached_until_the_file_changes(self):
        a = avatar.uris(self.src, 2)
        self.assertIs(avatar.uris(self.src, 2), a)


if __name__ == "__main__":
    unittest.main()
