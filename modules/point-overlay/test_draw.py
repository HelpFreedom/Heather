"""Рисование: пульсация плавная, линии не дрожат, подписи на экране, рисуется только рамка фигур."""

import math
import unittest

import cairo

import draw

COLOR = (1.0, 0.24, 0.55)


def shapes():
    return [
        {"kind": "arrow", "x1": 300, "y1": 300, "x2": 600, "y2": 500, "color": COLOR, "label": "сюда"},
        {"kind": "box", "x": 900, "y": 100, "w": 200, "h": 120, "color": COLOR, "label": "рамка"},
        {"kind": "circle", "cx": 1500, "cy": 700, "r": 60, "color": COLOR, "label": ""},
        {"kind": "label", "x": 960, "y": 1000, "color": COLOR, "label": "подпись"},
        {"kind": "marker", "cx": 1890, "cy": 30, "n": 3, "color": COLOR, "label": "край"},
    ]


def render(items, p, w=1920, h=1080):
    surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, w, h)
    cr = cairo.Context(surf)
    draw.draw(cr, items, p)
    surf.flush()
    return surf


def pixel(surf, x, y):
    data = surf.get_data()
    i = y * surf.get_stride() + x * 4
    b, g, r, a = data[i], data[i + 1], data[i + 2], data[i + 3]
    return r, g, b, a


class TestPulse(unittest.TestCase):
    def test_range_and_smooth(self):
        prev = draw.pulse(0)
        self.assertAlmostEqual(prev, 0.0)
        self.assertAlmostEqual(draw.pulse(draw.PERIOD / 2), 1.0)
        for i in range(1, 400):
            v = draw.pulse(i * 0.01)
            self.assertTrue(0.0 <= v <= 1.0)
            self.assertLess(abs(v - prev), 0.03)      # без рывков между кадрами
            prev = v


class TestLayout(unittest.TestCase):
    def test_pills_inside_screen(self):
        items, _ = draw.layout(shapes(), 1920, 1080)
        for it in items:
            if it.get("pill"):
                x, y, w, h, _ = it["pill"]
                self.assertGreaterEqual(x, 0)
                self.assertGreaterEqual(y, 0)
                self.assertLessEqual(x + w, 1920)
                self.assertLessEqual(y + h, 1080)
        # у маркера в правом углу подпись ушла влево
        marker = items[4]
        self.assertLess(marker["pill"][0], marker["cx"])
        # у рамки подпись над ней
        box = items[1]
        self.assertLess(box["pill"][1] + box["pill"][3], box["y"])

    def test_bounds_cover_everything_drawn(self):
        items, (bx, by, bw, bh) = draw.layout(shapes(), 1920, 1080)
        surf = render(items, 1.0)
        data = surf.get_data()
        stride = surf.get_stride()
        outside = 0
        for y in range(0, 1080, 3):
            row = y * stride
            for x in range(0, 1920, 3):
                if data[row + x * 4 + 3] and not (bx <= x < bx + bw and by <= y < by + bh):
                    outside += 1
        self.assertEqual(outside, 0)

    def test_empty(self):
        items, bounds = draw.layout([], 100, 100)
        self.assertEqual(items, [])
        self.assertEqual(bounds, (0, 0, 0, 0))


class TestDraw(unittest.TestCase):
    def test_shapes_are_drawn_where_asked(self):
        items, _ = draw.layout(shapes(), 1920, 1080)
        surf = render(items, 0.5)
        # середина стрелки, рамка, кружок — непрозрачные и цвета фигуры
        for x, y in ((450, 400), (900, 160), (1500, 640)):
            r, g, b, a = pixel(surf, x, y)
            self.assertEqual(a, 255, (x, y))
            self.assertGreater(r, 200, (x, y))
        # центр кружка и далеко от всех фигур — прозрачно
        self.assertEqual(pixel(surf, 1500, 700)[3], 0)
        self.assertEqual(pixel(surf, 100, 900)[3], 0)

    def test_pulse_does_not_move_lines(self):
        """Пульсирует только свечение: сама линия и подписи в каждом кадре на одном месте."""
        items, _ = draw.layout(shapes(), 1920, 1080)
        a, b = render(items, 0.0), render(items, 1.0)
        for x, y in ((450, 400), (900, 160), (1500, 640), (1890, 30)):
            self.assertEqual(pixel(a, x, y), pixel(b, x, y), (x, y))
        pill = items[3]["pill"]
        cx, cy = int(pill[0] + 3), int(pill[1] + pill[3] / 2)
        self.assertEqual(pixel(a, cx, cy), pixel(b, cx, cy))
        # а свечение меняется
        # точка в 10 пикселях от оси стрелки по нормали: за контуром (5,5), внутри свечения
        # при полном вдохе (13,5), но вне его при выдохе (7,5)
        d = math.hypot(300, 200)
        nx, ny = -200 / d, 300 / d
        halo = (round(450 + nx * 10), round(400 + ny * 10))
        self.assertEqual(pixel(a, *halo)[3], 0)
        self.assertNotEqual(pixel(a, *halo), pixel(b, *halo))

    def test_label_readable_on_any_background(self):
        """Подпись — на тёмной плашке: одинакова и поверх белого, и поверх чёрного."""
        items, _ = draw.layout([shapes()[3]], 1920, 1080)
        x, y, w, h, _ = items[0]["pill"]
        surf = render(items, 0.5)
        r, g, b, a = pixel(surf, int(x + 4), int(y + h / 2))
        self.assertGreater(a, 200)                  # плашка почти непрозрачная
        self.assertLess(max(r, g, b), 60)           # и тёмная

    def test_marker_number_contrast(self):
        self.assertEqual(draw._text_color((1, 1, 0)), (0, 0, 0))
        self.assertEqual(draw._text_color((0.2, 0.2, 0.8)), (1, 1, 1))

    def test_clear_makes_transparent(self):
        surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, 10, 10)
        cr = cairo.Context(surf)
        cr.set_source_rgba(1, 1, 1, 1)
        cr.paint()
        draw.clear(cr)
        surf.flush()
        self.assertEqual(pixel(surf, 5, 5), (0, 0, 0, 0))

    def test_measure(self):
        w1, h1, asc = draw.measure("a")
        w2, h2, _ = draw.measure("aaaa")
        self.assertGreater(w2, w1 * 3)
        self.assertGreater(h1, 10)
        self.assertTrue(0 < asc < h1)
        self.assertTrue(math.isfinite(w2))


if __name__ == "__main__":
    unittest.main()
