"""Рисование фигур оверлея (чистый cairo, без GTK — проверяется тестами на картинке в памяти).

Каждая линия рисуется в три слоя: мягкое свечение цветом (оно и пульсирует — меняются только
прозрачность и толщина, положение не двигается, поэтому без дрожания), тёмный контур
(видно на светлом фоне) и сама яркая линия (видно на тёмном). Подписи — белый текст на тёмной
плашке с цветной каймой: читаются на любом фоне. Подписи не пульсируют.

layout() раскладывает подписи один раз при показе и считает рамку, которую нужно
перерисовывать: в простое оверлей не рисует вообще, а при пульсации — только эту рамку.
"""

from __future__ import annotations

import math

import cairo

FONT = "DejaVu Sans"
LABEL_SIZE = 22           # логических точек
MARKER_SIZE = 23
STROKE = 7
HALO = 20                 # насколько свечение выходит за линию (максимум)
HEAD_LEN, HEAD_HALF = 34, 19
MARKER_R = 22
PAD_X, PAD_Y = 12, 7
PERIOD = 1.6              # секунд на один вдох пульсации
DARK = (0.04, 0.04, 0.06)


def pulse(t: float) -> float:
    """0…1, плавно (косинус): мягкий вдох-выдох без рывков."""
    return 0.5 - 0.5 * math.cos(2 * math.pi * (t % PERIOD) / PERIOD)


def _font(cr, size: float) -> None:
    cr.select_font_face(FONT, cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
    cr.set_font_size(size)


_MEASURE = None


def measure(text: str, size: float = LABEL_SIZE) -> tuple[float, float, float]:
    """(ширина, высота строки, ascent) текста в логических точках."""
    global _MEASURE
    if _MEASURE is None:
        _MEASURE = cairo.Context(cairo.ImageSurface(cairo.FORMAT_ARGB32, 1, 1))
    cr = _MEASURE
    _font(cr, size)
    asc, desc = cr.font_extents()[:2]
    return cr.text_extents(text).x_advance, asc + desc, asc


def _clamp_box(x, y, w, h, W, H):
    x = min(max(x, 4.0), max(4.0, W - w - 4))
    y = min(max(y, 4.0), max(4.0, H - h - 4))
    return x, y


def layout(shapes: list[dict], W: float, H: float, measure=measure) -> tuple[list[dict], tuple]:
    """Фигуры → (фигуры с плашками подписей «pill», рамка перерисовки (x, y, w, h))."""
    items = []
    x0 = y0 = math.inf
    x1 = y1 = -math.inf

    def grow(a, b, c, d):
        nonlocal x0, y0, x1, y1
        x0, y0, x1, y1 = min(x0, a), min(y0, b), max(x1, c), max(y1, d)

    m = STROKE + HALO
    for s in shapes:
        it = dict(s)
        k = s["kind"]
        if k == "arrow":
            grow(min(s["x1"], s["x2"]) - m - HEAD_HALF, min(s["y1"], s["y2"]) - m - HEAD_HALF,
                 max(s["x1"], s["x2"]) + m + HEAD_HALF, max(s["y1"], s["y2"]) + m + HEAD_HALF)
        elif k == "box":
            grow(s["x"] - m, s["y"] - m, s["x"] + s["w"] + m, s["y"] + s["h"] + m)
        elif k == "circle":
            grow(s["cx"] - s["r"] - m, s["cy"] - s["r"] - m, s["cx"] + s["r"] + m, s["cy"] + s["r"] + m)
        elif k == "marker":
            r = MARKER_R + HALO
            grow(s["cx"] - r, s["cy"] - r, s["cx"] + r, s["cy"] + r)

        text = s.get("label") or ""
        if text:
            tw, th, asc = measure(text, LABEL_SIZE)
            pw, ph = tw + 2 * PAD_X, th + 2 * PAD_Y
            gap = 12
            if k == "label":
                px, py = s["x"] - pw / 2, s["y"] - ph / 2
            elif k == "arrow":
                dx, dy = s["x2"] - s["x1"], s["y2"] - s["y1"]
                d = math.hypot(dx, dy) or 1.0
                ux, uy = dx / d, dy / d
                # плашка у хвоста, с противоположной от цели стороны
                cx = s["x1"] - ux * (pw / 2 + gap)
                cy = s["y1"] - uy * (ph / 2 + gap)
                px, py = cx - pw / 2, cy - ph / 2
            elif k == "box":
                px = s["x"] + s["w"] / 2 - pw / 2
                py = s["y"] - ph - gap - STROKE
                if py < 4:
                    py = s["y"] + s["h"] + gap + STROKE
                    if py + ph > H - 4:
                        py = s["y"] + gap
            elif k == "circle":
                px = s["cx"] - pw / 2
                py = s["cy"] - s["r"] - ph - gap - STROKE
                if py < 4:
                    py = s["cy"] + s["r"] + gap + STROKE
            else:  # marker
                px = s["cx"] + MARKER_R + gap
                py = s["cy"] - ph / 2
                if px + pw > W - 4:
                    px = s["cx"] - MARKER_R - gap - pw
            px, py = _clamp_box(px, py, pw, ph, W, H)
            it["pill"] = (px, py, pw, ph, asc)
            grow(px - 3, py - 3, px + pw + 3, py + ph + 3)
        items.append(it)

    if x0 is math.inf:
        return items, (0, 0, 0, 0)
    bx0, by0 = max(0, math.floor(x0)), max(0, math.floor(y0))
    bx1, by1 = min(math.ceil(W), math.ceil(x1)), min(math.ceil(H), math.ceil(y1))
    return items, (bx0, by0, max(0, bx1 - bx0), max(0, by1 - by0))


# ---------------------------------------------------------------- рисование

def _rounded(cr, x, y, w, h, r):
    r = max(0.0, min(r, w / 2, h / 2))
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -math.pi / 2, 0)
    cr.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
    cr.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
    cr.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
    cr.close_path()


def _three_layers(cr, rgb, p, paths):
    """paths: [(построить_путь, заливать?)] — свечение, контур, линия."""
    cr.set_line_cap(cairo.LINE_CAP_ROUND)
    cr.set_line_join(cairo.LINE_JOIN_ROUND)
    cr.set_line_width(STROKE + 8 + (HALO - 8) * p)
    cr.set_source_rgba(*rgb, 0.10 + 0.30 * p)
    for build, _fill in paths:
        cr.new_path()
        build()
        cr.stroke()
    cr.set_line_width(STROKE + 4)
    cr.set_source_rgba(*DARK, 0.85)
    for build, fill in paths:
        cr.new_path()
        build()
        if fill:
            cr.fill_preserve()
        cr.stroke()
    cr.set_line_width(STROKE)
    cr.set_source_rgba(*rgb, 1.0)
    for build, fill in paths:
        cr.new_path()
        build()
        if fill:
            cr.fill_preserve()
        cr.stroke()


def _arrow(cr, s, p):
    x1, y1, x2, y2 = s["x1"], s["y1"], s["x2"], s["y2"]
    d = math.hypot(x2 - x1, y2 - y1) or 1.0
    ux, uy = (x2 - x1) / d, (y2 - y1) / d
    bx, by = x2 - ux * HEAD_LEN, y2 - uy * HEAD_LEN
    nx, ny = -uy, ux

    def shaft():
        cr.move_to(x1, y1)
        cr.line_to(bx + ux * 2, by + uy * 2)

    def head():
        cr.move_to(x2, y2)
        cr.line_to(bx + nx * HEAD_HALF, by + ny * HEAD_HALF)
        cr.line_to(bx - nx * HEAD_HALF, by - ny * HEAD_HALF)
        cr.close_path()

    _three_layers(cr, s["color"], p, [(shaft, False), (head, True)])


def _box(cr, s, p):
    _three_layers(cr, s["color"], p,
                  [(lambda: _rounded(cr, s["x"], s["y"], s["w"], s["h"], 8), False)])


def _circle(cr, s, p):
    def path():
        cr.new_sub_path()
        cr.arc(s["cx"], s["cy"], s["r"], 0, 2 * math.pi)
    _three_layers(cr, s["color"], p, [(path, False)])


def _text_color(rgb):
    return (0, 0, 0) if 0.299 * rgb[0] + 0.587 * rgb[1] + 0.114 * rgb[2] > 0.6 else (1, 1, 1)


def _marker(cr, s, p):
    cx, cy, rgb = s["cx"], s["cy"], s["color"]
    cr.new_path()
    cr.arc(cx, cy, MARKER_R + 6 + (HALO - 8) * p, 0, 2 * math.pi)
    cr.set_source_rgba(*rgb, 0.10 + 0.30 * p)
    cr.fill()
    cr.arc(cx, cy, MARKER_R + 3, 0, 2 * math.pi)
    cr.set_source_rgba(*DARK, 0.9)
    cr.fill()
    cr.arc(cx, cy, MARKER_R, 0, 2 * math.pi)
    cr.set_source_rgba(*rgb, 1.0)
    cr.fill()
    text = str(s.get("n", ""))
    _font(cr, MARKER_SIZE)
    ext = cr.text_extents(text)
    cr.move_to(cx - ext.x_bearing - ext.width / 2, cy - ext.y_bearing - ext.height / 2)
    cr.set_source_rgba(*_text_color(rgb), 1.0)
    cr.show_text(text)


def _pill(cr, s):
    px, py, pw, ph, asc = s["pill"]
    _rounded(cr, px, py, pw, ph, min(ph / 2, 14))
    cr.set_source_rgba(*DARK, 0.86)
    cr.fill_preserve()
    cr.set_line_width(2.5)
    cr.set_source_rgba(*s["color"], 1.0)
    cr.stroke()
    _font(cr, LABEL_SIZE)
    cr.move_to(px + PAD_X, py + PAD_Y + asc)
    cr.set_source_rgba(1, 1, 1, 1)
    cr.show_text(s["label"])


DRAW = {"arrow": _arrow, "box": _box, "circle": _circle, "marker": _marker}


def clear(cr) -> None:
    cr.save()
    cr.set_operator(cairo.OPERATOR_SOURCE)
    cr.set_source_rgba(0, 0, 0, 0)
    cr.paint()
    cr.restore()


def draw(cr, items: list[dict], p: float) -> None:
    """Нарисовать разложенные фигуры; p — фаза пульсации 0…1."""
    clear(cr)
    for it in items:
        fn = DRAW.get(it["kind"])
        if fn:
            cr.save()
            fn(cr, it, p)
            cr.restore()
    for it in items:                 # подписи — поверх всех линий
        if it.get("pill"):
            cr.save()
            _pill(cr, it)
            cr.restore()
