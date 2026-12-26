"""Пересчёт координат и сетки на разных мониторах и масштабах, разбор фигур, ограничение секунд."""

import math
import unittest

from geometry import (MAX_SHAPES, Grid, Monitor, ShapeError, Space, clamp_seconds, col_index,
                      col_name, default_cell, normalize_shapes)

RED = (1.0, 0.0, 0.0)


def mon(name="DP-2", w=1920, h=1080, scale=1.0, x=0, y=0):
    return Monitor(name=name, x=x, y=y, width=w, height=h, scale=scale)


class TestGrid(unittest.TestCase):
    def test_column_names_roundtrip(self):
        self.assertEqual(col_name(0), "A")
        self.assertEqual(col_name(25), "Z")
        self.assertEqual(col_name(26), "AA")
        self.assertEqual(col_name(27), "AB")
        for i in range(0, 120):
            self.assertEqual(col_index(col_name(i)), i)

    def test_default_grid_1080p(self):
        g = Grid(1920, 1080, default_cell(1920, 1080))
        self.assertEqual(g.cell, 80)
        self.assertEqual((g.cols, g.rows), (24, 14))
        self.assertEqual(g.last(), "X14")
        self.assertEqual(g.rect(*g.parse("A1")), (0, 0, 80, 80))
        # последняя строка неполная: 1080 - 13*80 = 40
        self.assertEqual(g.rect(*g.parse("X14")), (1840, 1040, 80, 40))

    def test_vertical_monitor_grid(self):
        g = Grid(1080, 1920, default_cell(1080, 1920))
        self.assertEqual((g.cols, g.rows), (14, 24))
        self.assertEqual(g.parse("N24"), (13, 23))
        with self.assertRaises(ShapeError):
            g.parse("O1")                    # столбца O на вертикальном мониторе нет

    def test_parse_case_spaces_and_errors(self):
        g = Grid(1920, 1080, 80)
        self.assertEqual(g.parse(" c 4 "), (2, 3))
        for bad in ("", "4C", "C0", "Y1", "A15", "C4E", "привет"):
            with self.assertRaises(ShapeError, msg=bad):
                g.parse(bad)

    def test_range_and_cell_at(self):
        g = Grid(1920, 1080, 80)
        self.assertEqual(g.range_rect("C4:E6"), (160, 240, 240, 240))
        self.assertEqual(g.range_rect("E6:C4"), (160, 240, 240, 240))   # порядок не важен
        self.assertEqual(g.cell_at(165, 245), "C4")
        self.assertEqual(g.cell_at(99999, -5), "X1")                      # прижато к краю
        with self.assertRaises(ShapeError):
            g.range_rect("A1:B2:C3")

    def test_cell_size_bounds(self):
        self.assertEqual(default_cell(100, 100), 32)
        self.assertEqual(default_cell(20000, 20000), 400)


class TestSpace(unittest.TestCase):
    def test_scale_1(self):
        sp = Space(mon(), 1920, 1080, 80)
        self.assertEqual(sp.to_logical(960, 540), (960, 540))
        self.assertEqual(sp.point("A1", "t"), (40, 40))

    def test_scale_2(self):
        m = mon(scale=2.0)                     # логически 1920×1080, физически 3840×2160
        sp = Space.default(m)
        self.assertEqual((sp.img_w, sp.img_h), (3840, 2160))
        self.assertEqual(sp.cell, 160)
        self.assertEqual(sp.to_logical(3840, 2160), (1920, 1080))
        self.assertEqual(sp.to_logical(*sp.point("A1", "t")), (40, 40))
        self.assertAlmostEqual(sp.k, 0.5)

    def test_fractional_scale(self):
        m = mon(w=1280, h=720, scale=1.5)     # физически 1920×1080
        sp = Space.default(m)
        self.assertEqual((sp.img_w, sp.img_h), (1920, 1080))
        x, y = sp.to_logical(960, 540)
        self.assertAlmostEqual(x, 640)
        self.assertAlmostEqual(y, 360)

    def test_rotated_monitor(self):
        m = mon("HDMI-A-2", w=1080, h=1920)    # повёрнут: grim отдаёт 1080×1920
        sp = Space.default(m)
        self.assertEqual((sp.img_w, sp.img_h), (1080, 1920))
        self.assertEqual(sp.to_logical(*sp.point("N24", "t")), (1060, 1880))   # столбец N неполный: 1040–1080

    def test_downscaled_snapshot(self):
        # 4K-монитор, снимок ужат до 2560×1440, монитор логически 1920×1080 (масштаб 2)
        sp = Space(mon(scale=2.0), 2560, 1440, 107)
        x, y = sp.to_logical(1280, 720)
        self.assertAlmostEqual(x, 960)
        self.assertAlmostEqual(y, 540)

    def test_point_formats(self):
        sp = Space(mon(), 1920, 1080, 80)
        self.assertEqual(sp.point([100, 200], "t"), (100, 200))
        self.assertEqual(sp.point({"x": 5, "y": 6}, "t"), (5, 6))
        self.assertEqual(sp.point("C4:D4", "t"), (240, 280))     # центр диапазона
        for bad in ([1], [1, 2, 3], "zz", [True, 1], ["a", 1], [float("nan"), 1], [5000, 10]):
            with self.assertRaises(ShapeError, msg=repr(bad)):
                sp.point(bad, "t")

    def test_slightly_outside_is_clamped(self):
        sp = Space(mon(), 1920, 1080, 80)
        x, y = sp.point([1930, -10], "t")             # чуть за краем — прощаем
        self.assertEqual(sp.to_logical(x, y), (1920, 0))

    def test_rect_formats(self):
        sp = Space(mon(), 1920, 1080, 80)
        self.assertEqual(sp.rect([10, 20, 30, 40], "t"), (10, 20, 30, 40))
        self.assertEqual(sp.rect([40, 60, -30, -40], "t"), (10, 20, 30, 40))
        self.assertEqual(sp.rect({"x": 1, "y": 2, "w": 3, "h": 4}, "t"), (1, 2, 3, 4))
        self.assertEqual(sp.rect("B2", "t"), (80, 80, 80, 80))
        for bad in ([1, 2, 0, 5], [1, 2, 3], "B2:", [0, 0, 9000, 10]):
            with self.assertRaises(ShapeError, msg=repr(bad)):
                sp.rect(bad, "t")

    def test_monitor_dict_roundtrip(self):
        m = Monitor("eDP-1", 3000, 0, 1920, 1080, 1.25, True, True, "mpv", "x")
        self.assertEqual(Monitor.from_dict(m.to_dict()), m)
        self.assertEqual(m.geom(), {"name": "eDP-1", "x": 3000, "y": 0, "width": 1920,
                                    "height": 1080})


class TestSeconds(unittest.TestCase):
    def test_limits(self):
        self.assertEqual(clamp_seconds(None), (8, ""))
        self.assertEqual(clamp_seconds(15)[0], 15)
        self.assertEqual(clamp_seconds(61)[0], 60)
        self.assertTrue(clamp_seconds(61)[1])
        self.assertEqual(clamp_seconds(10_000)[0], 60)
        self.assertEqual(clamp_seconds(0)[0], 1)
        self.assertEqual(clamp_seconds(-5)[0], 1)
        self.assertEqual(clamp_seconds("abc")[0], 8)
        self.assertEqual(clamp_seconds(float("inf"))[0], 8)
        self.assertEqual(clamp_seconds("12")[0], 12)


class TestShapes(unittest.TestCase):
    def setUp(self):
        self.sp = Space(mon(), 1920, 1080, 80)

    def norm(self, shapes, sp=None):
        return normalize_shapes(shapes, sp or self.sp, RED)

    def test_all_kinds(self):
        out, warns = self.norm([
            {"type": "arrow", "to": "C4", "from": [800, 600], "label": "сюда"},
            {"type": "box", "rect": "C4:E6"},
            {"type": "circle", "at": [100, 100], "r": 30},
            {"type": "label", "at": "J7", "text": "Подпись"},
            {"type": "marker", "at": "A1"}, {"type": "marker", "at": "B1"},
            {"type": "marker", "at": "C1", "n": 7}])
        self.assertEqual(warns, [])
        kinds = [s["kind"] for s in out]
        self.assertEqual(kinds, ["arrow", "box", "circle", "label", "marker", "marker", "marker"])
        a = out[0]
        self.assertEqual((a["x2"], a["y2"]), (200, 280))
        self.assertEqual((a["x1"], a["y1"]), (800, 600))
        self.assertEqual(a["label"], "сюда")
        self.assertEqual(a["color"], list(RED))
        self.assertEqual((out[1]["x"], out[1]["y"], out[1]["w"], out[1]["h"]), (160, 240, 240, 240))
        self.assertEqual((out[2]["cx"], out[2]["cy"], out[2]["r"]), (100, 100, 30))
        self.assertEqual((out[3]["x"], out[3]["y"], out[3]["label"]), (760, 520, "Подпись"))
        self.assertEqual([s["n"] for s in out[4:]], [1, 2, 7])

    def test_coordinates_follow_scale(self):
        sp = Space.default(mon(scale=2.0))        # снимок 3840×2160
        out, _ = normalize_shapes([{"type": "box", "rect": [400, 200, 800, 400]},
                                   {"type": "circle", "at": [200, 200], "r": 100}], sp, RED)
        self.assertEqual((out[0]["x"], out[0]["y"], out[0]["w"], out[0]["h"]), (200, 100, 400, 200))
        self.assertEqual(out[1]["r"], 50)         # радиус тоже в логических точках

    def test_circle_around_cell(self):
        out, _ = self.norm([{"type": "circle", "at": "B2"}])
        c = out[0]
        self.assertEqual((c["cx"], c["cy"]), (120, 120))
        self.assertGreater(c["r"], 40 * math.sqrt(2))   # обводит всю клетку

    def test_arrow_auto_from_stays_on_screen(self):
        for target in ("A1", "X1", "A14", "X14", "L7"):
            out, _ = self.norm([{"type": "arrow", "to": target}])
            a = out[0]
            self.assertTrue(0 <= a["x1"] <= 1920 and 0 <= a["y1"] <= 1080, target)
            self.assertGreater(math.hypot(a["x2"] - a["x1"], a["y2"] - a["y1"]), 40, target)

    def test_arrow_too_short_is_fixed(self):
        out, warns = self.norm([{"type": "arrow", "to": [500, 500], "from": [505, 505]}])
        a = out[0]
        self.assertGreater(math.hypot(a["x2"] - a["x1"], a["y2"] - a["y1"]), 100)
        self.assertTrue(warns)

    def test_label_truncated_and_cleaned(self):
        long = "очень длинная подпись, которая точно не влезет в сорок символов"
        out, warns = self.norm([{"type": "label", "at": "A1", "text": long + "\x07\n"}])
        self.assertLessEqual(len(out[0]["label"]), 40)
        self.assertTrue(out[0]["label"].endswith("…"))
        self.assertNotIn("\x07", out[0]["label"])
        self.assertTrue(warns)

    def test_text_works_as_label(self):
        out, _ = self.norm([{"type": "arrow", "to": "B2", "text": "сюда"}])
        self.assertEqual(out[0]["label"], "сюда")

    def test_per_shape_color(self):
        out, warns = self.norm([{"type": "box", "rect": "A1", "color": "yellow"},
                                {"type": "box", "rect": "A1", "color": "не цвет"}])
        self.assertNotEqual(out[0]["color"], list(RED))
        self.assertEqual(out[1]["color"], list(RED))
        self.assertTrue(warns)

    def test_errors(self):
        bad = [
            [], "arrow", [1], [{"type": "spiral", "at": "A1"}], [{"type": "arrow"}],
            [{"type": "box"}], [{"type": "label", "at": "A1"}], [{"type": "label", "at": "A1", "text": "  "}],
            [{"type": "marker"}], [{"type": "circle"}], [{"type": "arrow", "to": "Z99"}],
            [{"type": "box", "rect": [0, 0, 5000, 5000]}],
        ]
        for shapes in bad:
            with self.assertRaises(ShapeError, msg=repr(shapes)):
                self.norm(shapes)

    def test_too_many_shapes(self):
        out, warns = self.norm([{"type": "marker", "at": "A1"}] * (MAX_SHAPES + 5))
        self.assertEqual(len(out), MAX_SHAPES)
        self.assertTrue(warns)

    def test_single_dict_and_aliases(self):
        out, _ = self.norm({"type": "Стрелка", "at": "B2"})
        self.assertEqual(out[0]["kind"], "arrow")
        out, _ = self.norm([{"type": "numbered", "at": "B2"}, {"type": "rect", "at": "B2"}])
        self.assertEqual([s["kind"] for s in out], ["marker", "box"])


if __name__ == "__main__":
    unittest.main()
