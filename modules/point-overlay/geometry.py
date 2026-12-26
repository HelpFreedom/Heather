"""Мониторы, сетка клеток и фигуры: всё, что считается, а не рисуется.

Три системы координат:
  * пиксели снимка   — картинка, которую Хизер видит через Read (img_w × img_h);
  * клетки сетки     — «C4»: столбцы буквами слева направо (A…Z, AA…), строки числами
                        сверху вниз с 1; «C4:E6» — прямоугольник из клеток;
  * логические точки монитора — то, в чём рисует оверлей (размер монитора с учётом
    масштаба и поворота, левый верхний угол монитора — 0,0).

Пересчёт пикселей снимка в логические точки — простая пропорция img → монитор: так
одинаково верно для масштаба 1, 1.5, 2 и для повёрнутого монитора (grim уже отдаёт
снимок в той ориентации, в которой монитор виден).
"""

from __future__ import annotations

import math
import re
from dataclasses import asdict, dataclass

from common import clean_text, parse_color

GRID_TARGET = 24          # столько клеток по длинной стороне снимка
MIN_CELL, MAX_CELL = 32, 400
MAX_SHAPES = 12
LABEL_MAX = 40
SECONDS_DEFAULT, SECONDS_MIN, SECONDS_MAX = 8, 1, 60
CELL_RE = re.compile(r"^\s*([A-Za-z]{1,2})\s*(\d{1,3})\s*$")


class ShapeError(ValueError):
    """Фигура описана так, что её не нарисовать; текст — для Хизер."""


@dataclass
class Monitor:
    name: str
    x: int                 # логическое положение на общем холсте
    y: int
    width: int             # логический размер
    height: int
    scale: float = 1.0     # физические пиксели на логическую точку
    active: bool = False
    fullscreen: bool = False
    appid: str = ""
    title: str = ""

    @property
    def phys(self) -> tuple[int, int]:
        return round(self.width * self.scale), round(self.height * self.scale)

    def geom(self) -> dict:
        return {"name": self.name, "x": self.x, "y": self.y,
                "width": self.width, "height": self.height}

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "Monitor":
        return cls(**{k: d[k] for k in cls.__dataclass_fields__ if k in d})


def clamp_seconds(value) -> tuple[int, str]:
    """(секунды, предупреждение). По умолчанию 8, от 1 до 60."""
    if value is None or value == "":
        return SECONDS_DEFAULT, ""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return SECONDS_DEFAULT, f"seconds «{str(value)[:20]}» не число — беру {SECONDS_DEFAULT} с."
    if not math.isfinite(v):
        return SECONDS_DEFAULT, f"seconds не число — беру {SECONDS_DEFAULT} с."
    if v > SECONDS_MAX:
        return SECONDS_MAX, f"Дольше {SECONDS_MAX} с нельзя — покажу {SECONDS_MAX} с."
    if v < SECONDS_MIN:
        return SECONDS_MIN, f"Меньше {SECONDS_MIN} с не бывает — покажу {SECONDS_MIN} с."
    return int(round(v)), ""


# ---------------------------------------------------------------- сетка

def col_name(i: int) -> str:
    """0 → A, 25 → Z, 26 → AA."""
    s = ""
    i += 1
    while i:
        i, r = divmod(i - 1, 26)
        s = chr(65 + r) + s
    return s


def col_index(name: str) -> int:
    n = 0
    for ch in name.upper():
        n = n * 26 + (ord(ch) - 64)
    return n - 1


def default_cell(img_w: int, img_h: int) -> int:
    return max(MIN_CELL, min(MAX_CELL, round(max(img_w, img_h) / GRID_TARGET)))


@dataclass(frozen=True)
class Grid:
    img_w: int
    img_h: int
    cell: int

    @property
    def cols(self) -> int:
        return max(1, math.ceil(self.img_w / self.cell))

    @property
    def rows(self) -> int:
        return max(1, math.ceil(self.img_h / self.cell))

    def name(self, col: int, row: int) -> str:
        return f"{col_name(col)}{row + 1}"

    def last(self) -> str:
        return self.name(self.cols - 1, self.rows - 1)

    def parse(self, text: str) -> tuple[int, int]:
        m = CELL_RE.match(text or "")
        if not m:
            raise ShapeError(f"«{str(text)[:20]}» — не клетка (нужно вроде C4).")
        col, row = col_index(m.group(1)), int(m.group(2)) - 1
        if not (0 <= col < self.cols and 0 <= row < self.rows):
            raise ShapeError(f"Клетки {m.group(1).upper()}{m.group(2)} нет: сетка от A1 до {self.last()}.")
        return col, row

    def rect(self, col: int, row: int) -> tuple[float, float, float, float]:
        x, y = col * self.cell, row * self.cell
        return x, y, min(self.cell, self.img_w - x), min(self.cell, self.img_h - y)

    def cell_at(self, x: float, y: float) -> str:
        col = min(self.cols - 1, max(0, int(x // self.cell)))
        row = min(self.rows - 1, max(0, int(y // self.cell)))
        return self.name(col, row)

    def range_rect(self, text: str) -> tuple[float, float, float, float]:
        """«C4» или «C4:E6» → (x, y, w, h) в пикселях снимка."""
        parts = str(text).split(":")
        if len(parts) > 2:
            raise ShapeError(f"«{str(text)[:20]}» — диапазон клеток пишется так: C4:E6.")
        a = self.parse(parts[0])
        b = self.parse(parts[1]) if len(parts) == 2 else a
        c0, c1 = sorted((a[0], b[0]))
        r0, r1 = sorted((a[1], b[1]))
        x0, y0, _, _ = self.rect(c0, r0)
        x1, y1, w1, h1 = self.rect(c1, r1)
        return x0, y0, x1 + w1 - x0, y1 + h1 - y0


# ---------------------------------------------------------------- пространство снимка

@dataclass
class Space:
    """Пиксели снимка конкретного монитора ↔ логические точки этого монитора."""
    monitor: Monitor
    img_w: int
    img_h: int
    cell: int

    @classmethod
    def default(cls, monitor: Monitor, cell: int | None = None) -> "Space":
        """Снимка нет — считаем, что «пиксели снимка» — физические пиксели монитора."""
        w, h = monitor.phys
        return cls(monitor, w, h, cell or default_cell(w, h))

    @property
    def grid(self) -> Grid:
        return Grid(self.img_w, self.img_h, self.cell)

    @property
    def k(self) -> float:
        """Логических точек на пиксель снимка (по ширине; пропорции сохраняются)."""
        return self.monitor.width / self.img_w

    def to_logical(self, x: float, y: float) -> tuple[float, float]:
        lx = x * self.monitor.width / self.img_w
        ly = y * self.monitor.height / self.img_h
        return (min(max(lx, 0.0), float(self.monitor.width)),
                min(max(ly, 0.0), float(self.monitor.height)))

    def _num(self, v, what: str) -> float:
        if isinstance(v, bool):
            raise ShapeError(f"{what}: «{v}» — не число.")
        if not isinstance(v, (int, float)) or not math.isfinite(v):
            try:
                v = float(v)
            except (TypeError, ValueError):
                raise ShapeError(f"{what}: «{str(v)[:20]}» — не число.") from None
            if not math.isfinite(v):
                raise ShapeError(f"{what}: не число.")
        return float(v)

    def _check_inside(self, x: float, y: float, what: str) -> None:
        # немного за краем — прощаем (прижмём), сильно мимо — скорее всего, перепутан монитор
        if not (-self.img_w * 0.05 <= x <= self.img_w * 1.05
                and -self.img_h * 0.05 <= y <= self.img_h * 1.05):
            raise ShapeError(f"{what}: точка ({x:.0f}, {y:.0f}) вне снимка "
                             f"{self.img_w}×{self.img_h}.")

    def point(self, spec, what: str) -> tuple[float, float]:
        """[x, y] / {"x", "y"} в пикселях снимка или клетка «C4» (её центр) → пиксели снимка."""
        if isinstance(spec, str):
            if ":" in spec:
                x, y, w, h = self.grid.range_rect(spec)
            else:
                x, y, w, h = self.grid.rect(*self.grid.parse(spec))
            return x + w / 2, y + h / 2
        if isinstance(spec, dict):
            spec = [spec.get("x"), spec.get("y")]
        if not isinstance(spec, (list, tuple)) or len(spec) != 2:
            raise ShapeError(f"{what}: нужна точка [x, y] в пикселях снимка или клетка вроде «C4».")
        x, y = self._num(spec[0], what), self._num(spec[1], what)
        self._check_inside(x, y, what)
        return x, y

    def rect(self, spec, what: str) -> tuple[float, float, float, float]:
        """[x, y, w, h] / {"x","y","w","h"} в пикселях снимка, «C4» или «C4:E6» → (x, y, w, h)."""
        if isinstance(spec, str):
            return self.grid.range_rect(spec)
        if isinstance(spec, dict):
            spec = [spec.get("x"), spec.get("y"), spec.get("w", spec.get("width")),
                    spec.get("h", spec.get("height"))]
        if not isinstance(spec, (list, tuple)) or len(spec) != 4:
            raise ShapeError(f"{what}: нужен прямоугольник [x, y, w, h] в пикселях снимка "
                             f"или клетки «C4» / «C4:E6».")
        x, y, w, h = (self._num(v, what) for v in spec)
        if w < 0:
            x, w = x + w, -w
        if h < 0:
            y, h = y + h, -h
        if w < 1 or h < 1:
            raise ShapeError(f"{what}: у прямоугольника нулевой размер.")
        self._check_inside(x, y, what)
        self._check_inside(x + w, y + h, what)
        return x, y, w, h

    def rect_logical(self, x, y, w, h) -> tuple[float, float, float, float]:
        x0, y0 = self.to_logical(x, y)
        x1, y1 = self.to_logical(x + w, y + h)
        return x0, y0, max(1.0, x1 - x0), max(1.0, y1 - y0)


# ---------------------------------------------------------------- фигуры

KINDS = {
    "arrow": "arrow", "стрелка": "arrow",
    "box": "box", "rect": "box", "рамка": "box",
    "circle": "circle", "круг": "circle", "кружок": "circle",
    "label": "label", "text": "label", "подпись": "label",
    "marker": "marker", "number": "marker", "numbered": "marker", "numbered_marker": "marker",
    "метка": "marker",
}
ARROW_LEN = 220           # логических точек: длина стрелки, если «from» не задан
MIN_ARROW = 48


def _auto_from(tx: float, ty: float, w: float, h: float) -> tuple[float, float]:
    """Хвост стрелки, если Хизер указала только цель: со стороны центра экрана, чтобы
    стрелка не уходила за край."""
    dx, dy = tx - w / 2, ty - h / 2
    d = math.hypot(dx, dy)
    if d < 1:
        dx, dy, d = 1.0, 1.0, math.sqrt(2)
    fx, fy = tx - dx / d * ARROW_LEN, ty - dy / d * ARROW_LEN
    return min(max(fx, 8.0), w - 8.0), min(max(fy, 8.0), h - 8.0)


def normalize_shapes(shapes, space: Space, color) -> tuple[list[dict], list[str]]:
    """Фигуры Хизер → фигуры оверлея в логических точках монитора. ShapeError — если
    что-то не нарисовать. Возвращает (фигуры, предупреждения)."""
    if isinstance(shapes, dict):
        shapes = [shapes]
    if not isinstance(shapes, list) or not shapes:
        raise ShapeError("shapes — непустой список фигур.")
    warns: list[str] = []
    if len(shapes) > MAX_SHAPES:
        warns.append(f"Фигур больше {MAX_SHAPES} — показываю первые {MAX_SHAPES}.")
        shapes = shapes[:MAX_SHAPES]
    mw, mh = float(space.monitor.width), float(space.monitor.height)
    out: list[dict] = []
    marker_n = 0
    for i, s in enumerate(shapes, 1):
        what = f"фигура {i}"
        if not isinstance(s, dict):
            raise ShapeError(f"{what}: нужен объект вроде {{\"type\": \"arrow\", \"to\": \"C4\"}}.")
        kind = KINDS.get(str(s.get("type", "")).strip().lower())
        if not kind:
            raise ShapeError(f"{what}: тип «{str(s.get('type'))[:20]}» неизвестен "
                             f"(arrow, box, circle, label, marker).")
        what = f"фигура {i} ({kind})"
        rgb = color
        if s.get("color") is not None:
            c = parse_color(s.get("color"))
            if c is None:
                warns.append(f"{what}: цвет «{str(s.get('color'))[:20]}» не понят — беру общий.")
            else:
                rgb = c
        raw_label = s.get("label")
        if raw_label is None:                 # «text» — тоже подпись (легко перепутать)
            raw_label = s.get("text")
        label = clean_text(raw_label, LABEL_MAX) if raw_label is not None else ""
        if raw_label is not None and len(" ".join(str(raw_label).split())) > LABEL_MAX:
            warns.append(f"{what}: подпись длиннее {LABEL_MAX} символов — обрезана.")
        d: dict = {"kind": kind, "color": list(rgb), "label": label}

        if kind == "arrow":
            to = s.get("to", s.get("at"))
            if to is None:
                raise ShapeError(f"{what}: нужна цель «to» (точка или клетка).")
            tx, ty = space.to_logical(*space.point(to, what))
            if s.get("from") is not None:
                fx, fy = space.to_logical(*space.point(s["from"], what))
                if math.hypot(tx - fx, ty - fy) < MIN_ARROW:
                    fx, fy = _auto_from(tx, ty, mw, mh)
                    warns.append(f"{what}: «from» слишком близко к цели — хвост отодвинут.")
            else:
                fx, fy = _auto_from(tx, ty, mw, mh)
            d.update(x1=fx, y1=fy, x2=tx, y2=ty)
        elif kind == "box":
            spec = s.get("rect", s.get("at"))
            if spec is None:
                raise ShapeError(f"{what}: нужен «rect»: [x, y, w, h] или клетки «C4:E6».")
            x, y, w, h = space.rect_logical(*space.rect(spec, what))
            d.update(x=x, y=y, w=w, h=h)
        elif kind == "circle":
            spec = s.get("at", s.get("rect"))
            if spec is None:
                raise ShapeError(f"{what}: нужен центр «at» (точка или клетка).")
            if isinstance(spec, str) or (isinstance(spec, (list, tuple)) and len(spec) == 4) \
                    or (isinstance(spec, dict) and ("w" in spec or "width" in spec)):
                x, y, w, h = space.rect_logical(*space.rect(spec, what))
                cx, cy, r = x + w / 2, y + h / 2, math.hypot(w, h) / 2 + 6
            else:
                cx, cy = space.to_logical(*space.point(spec, what))
                r = 0.0
            if s.get("r") is not None:
                r = space._num(s.get("r"), what) * space.k
            if r <= 0:
                r = 50.0
            d.update(cx=cx, cy=cy, r=min(max(r, 14.0), max(mw, mh) / 2))
        elif kind == "label":
            spec = s.get("at")
            if spec is None:
                raise ShapeError(f"{what}: нужна точка «at».")
            if not label:
                raise ShapeError(f"{what}: пустая подпись — нужен «text».")
            x, y = space.to_logical(*space.point(spec, what))
            d.update(x=x, y=y)
        elif kind == "marker":
            spec = s.get("at")
            if spec is None:
                raise ShapeError(f"{what}: нужна точка «at».")
            cx, cy = space.to_logical(*space.point(spec, what))
            marker_n += 1
            n = s.get("n")
            try:
                n = int(n) if n is not None else marker_n
            except (TypeError, ValueError):
                n = marker_n
            d.update(cx=cx, cy=cy, n=min(max(n, 0), 99))
        out.append(d)
    return out, warns
