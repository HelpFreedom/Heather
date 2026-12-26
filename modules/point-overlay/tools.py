"""Инструменты point-overlay для Хизер — MCP-сервер по stdio (JSON-RPC 2.0, строка = сообщение).

  snapshot — снимок монитора с сеткой клеток (путь к картинке — для Read);
  point    — показать поверх экрана стрелки, рамки, кружки, подписи, номера;
  clear    — убрать всё немедленно.

Оверлей — отдельный процесс (overlay.py), поднимается по первому point и сам выходит в простое.
"""

from __future__ import annotations

import json
import os
import signal
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from client import OverlayClient  # noqa: E402
from common import MONITOR_RE, is_recording, parse_color, wal_color  # noqa: E402
from geometry import (MAX_SHAPES, SECONDS_DEFAULT, SECONDS_MAX, Monitor, ShapeError,  # noqa: E402
                      Space, clamp_seconds, normalize_shapes)
from snapshot import KEEP_SEC, MIN_INTERVAL, Snapshotter  # noqa: E402

PROTOCOL = "2025-06-18"
META_FRESH = 10 * 60      # point без monitor: монитор последнего снимка, если он не старше

POINT_SPEC = {"oneOf": [
    {"type": "string", "description": "клетка «C4» (центр клетки)"},
    {"type": "array", "items": {"type": "number"}, "minItems": 2, "maxItems": 2,
     "description": "[x, y] в пикселях снимка"}]}
RECT_SPEC = {"oneOf": [
    {"type": "string", "description": "клетка «C4» или диапазон «C4:E6»"},
    {"type": "array", "items": {"type": "number"}, "minItems": 4, "maxItems": 4,
     "description": "[x, y, w, h] в пикселях снимка"}]}

TOOLS = [
    {
        "name": "snapshot",
        "description": (
            "Снимок монитора хозяина, чтобы понять, куда ему смотреть или нажать (игра, Blender, "
            "kadr, Slojka, любой редактор). На снимок наложена мелкая сетка с подписями клеток "
            "(A1 — левый верхний угол, буквы — столбцы, числа — строки). Возвращает путь к "
            "картинке во временной папке — открой её через Read, — размер и масштаб. Потом "
            "покажи хозяину место инструментом point, указывая клетки («C4», «C4:E6») или "
            "пиксели снимка. Только по делу, когда хозяин просит подсказать: не чаще раза в "
            f"{MIN_INTERVAL} с, во время записи экрана не работает. Снимок живёт "
            f"{KEEP_SEC // 60} мин. Похожее на пароли и ключи замазывается — не пересказывай."),
        "inputSchema": {"type": "object", "properties": {
            "monitor": {"type": "string",
                        "description": "Имя выхода Wayland. По умолчанию — активный"},
            "grid": {"type": "boolean", "description": "рисовать сетку (по умолчанию да)"},
            "cell": {"type": "integer", "description": "размер клетки в пикселях снимка, "
                                                       "32–400 (по умолчанию ≈1/24 экрана)"}}},
    },
    {
        "name": "point",
        "description": (
            "Показать хозяину прямо поверх экрана (и поверх полноэкранной игры), куда смотреть "
            "или нажать. Мышь и клавиатура проходят сквозь оверлей — игре он не мешает. "
            "Координаты — с последнего snapshot этого монитора: клетка «C4» (центр), диапазон "
            "«C4:E6» или пиксели снимка [x, y] / [x, y, w, h]. Фигуры (до "
            f"{MAX_SHAPES}): "
            "arrow {to, from?} — стрелка к цели (без from — хвост со стороны центра экрана); "
            "box {rect} — рамка; circle {at, r?} — кружок (at клеткой — обводит клетку); "
            "label {at, text} — подпись до 40 символов; marker {at, n?} — номер 1, 2, 3 для "
            "нескольких предметов. У любой фигуры можно label (короткая подпись рядом) и color. "
            f"Исчезает сама через seconds (по умолчанию {SECONDS_DEFAULT}, максимум "
            f"{SECONDS_MAX}). Во время записи экрана не показывается. Пример: "
            "shapes=[{\"type\":\"arrow\",\"to\":\"F7\",\"label\":\"Нажми сюда\"}]."),
        "inputSchema": {"type": "object", "properties": {
            "shapes": {"type": "array", "maxItems": MAX_SHAPES, "items": {
                "type": "object", "properties": {
                    "type": {"type": "string", "enum": ["arrow", "box", "circle", "label", "marker"]},
                    "to": POINT_SPEC, "from": POINT_SPEC, "at": POINT_SPEC, "rect": RECT_SPEC,
                    "r": {"type": "number", "description": "радиус кружка в пикселях снимка"},
                    "text": {"type": "string", "description": "текст для label"},
                    "label": {"type": "string", "description": "короткая подпись рядом с фигурой"},
                    "n": {"type": "integer", "description": "номер для marker (иначе по порядку)"},
                    "color": {"type": "string", "description": "#rrggbb или red, yellow, green, "
                                                               "cyan, blue, magenta, pink, white"}},
                "required": ["type"]}},
            "seconds": {"type": "number", "description": f"сколько показывать, 1–{SECONDS_MAX} с "
                                                         f"(по умолчанию {SECONDS_DEFAULT})"},
            "monitor": {"type": "string", "description": "по умолчанию — монитор последнего "
                                                         "снимка (если он свежий), иначе активный"},
            "color": {"type": "string", "description": "общий цвет; по умолчанию — яркий цвет "
                                                       "из палитры обоев хозяина"},
            "pulse": {"type": "boolean", "description": "мягкая пульсация (по умолчанию да)"}},
            "required": ["shapes"]},
    },
    {
        "name": "clear",
        "description": "Немедленно убрать с экрана всё, что показано через point.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def _text(s: str, error: bool = False) -> dict:
    return {"content": [{"type": "text", "text": s}], "isError": error}


class Server:
    def __init__(self, snap: Snapshotter | None = None, client: OverlayClient | None = None,
                 query=None, recording=is_recording, clock=time.time, color=wal_color):
        self.query = query
        self.snap = snap or Snapshotter(recording=recording, toplevels=self._toplevels)
        self.client = client or OverlayClient()
        self.recording = recording
        self.clock = clock
        self.color = color
        self.showed = False

    # --- мониторы ---
    def _monitors(self, with_toplevels: bool = False) -> dict:
        if self.query is None:
            from wayland_info import query
            self.query = query
        try:
            return self.query(with_toplevels=with_toplevels)
        except Exception:
            return {"monitors": [], "toplevels": []}

    def _toplevels(self) -> list:
        return self._monitors(with_toplevels=True).get("toplevels", [])

    def _pick(self, wanted, fallback: str | None = None) -> tuple[Monitor | None, str | None]:
        mons = self._monitors()["monitors"]
        names = ", ".join(m.name for m in mons) or "не найдены"
        if not mons:
            return None, "Не удалось узнать мониторы (композитор не ответил)."
        if wanted:
            wanted = str(wanted).strip()
            if not MONITOR_RE.match(wanted):
                return None, f"Странное имя монитора. Мониторы: {names}."
            m = next((m for m in mons if m.name.lower() == wanted.lower()), None)
            return (m, None) if m else (None, f"Нет монитора «{wanted}». Мониторы: {names}.")
        if fallback:
            m = next((m for m in mons if m.name == fallback), None)
            if m:
                return m, None
        m = next((m for m in mons if m.active), None)
        if m:
            return m, None
        if len(mons) == 1:
            return mons[0], None
        return None, f"Не знаю, какой монитор активный, — укажи monitor ({names})."

    # --- инструменты ---
    def snapshot(self, args: dict) -> dict:
        if self.recording():
            return _text("Идёт запись экрана — снимок не делаю.", True)
        left = self.snap.wait_left()
        if left > 0:
            return _text(f"Снимать можно не чаще раза в {MIN_INTERVAL} с. Подожди ещё "
                         f"{max(1, int(left + 0.999))} с.", True)
        mon, err = self._pick(args.get("monitor"))
        if err:
            return _text(err, True)
        cell = args.get("cell")
        if cell is not None:
            try:
                cell = min(max(int(cell), 32), 400)
            except (TypeError, ValueError):
                cell = None
        # свои стрелки на снимке не нужны: убрать перед съёмкой
        if self.client.request({"op": "clear"}) is not None:
            time.sleep(0.12)
        res = self.snap.take(mon, grid=args.get("grid", True) is not False, cell=cell)
        return _text(res["text"], not res["ok"])

    def point(self, args: dict) -> dict:
        if self.recording():
            return _text("Идёт запись экрана — ничего не показываю, чтобы не попасть в запись.",
                         True)
        meta = self.snap.load_meta() or {}
        fallback = None
        mm = meta.get("monitor") if isinstance(meta.get("monitor"), dict) else None
        if mm and self.clock() - float(meta.get("time") or 0) <= META_FRESH:
            fallback = mm.get("name")
        mon, err = self._pick(args.get("monitor"), fallback)
        if err:
            return _text(err, True)
        if mm and mm.get("name") == mon.name:
            try:
                space = Space(mon, int(meta["img_w"]), int(meta["img_h"]), int(meta["cell"]))
            except (KeyError, TypeError, ValueError):
                space = Space.default(mon)
        else:
            space = Space.default(mon)
        seconds, swarn = clamp_seconds(args.get("seconds"))
        color = self.color()
        if args.get("color") is not None:
            c = parse_color(args.get("color"))
            if c is None:
                swarn = (swarn + " " if swarn else "") + "Цвет не понят — беру цвет по умолчанию."
            else:
                color = c
        try:
            shapes, warns = normalize_shapes(args.get("shapes"), space, color)
        except ShapeError as e:
            return _text(f"Не показала: {e}", True)
        resp = self.client.send({"op": "show", "monitor": mon.geom(), "shapes": shapes,
                                 "seconds": seconds, "pulse": args.get("pulse", True) is not False},
                                start=True)
        if resp is None:
            return _text("Оверлей не запустился (нет Wayland-дисплея или GTK layer-shell). "
                         "Подробности — в run/overlay.log модуля.", True)
        if not resp.get("ok"):
            if resp.get("recording"):
                return _text("Идёт запись экрана — ничего не показываю.", True)
            return _text(f"Оверлей отказал: {resp.get('error', 'без объяснений')}", True)
        self.showed = True
        kinds = {"arrow": "стрелка", "box": "рамка", "circle": "кружок", "label": "подпись",
                 "marker": "номер"}
        what = ", ".join(kinds[s["kind"]] for s in shapes)
        lines = [f"Показываю на мониторе {mon.name} {seconds} с: {what}. Убрать раньше — clear."]
        if not (mm and mm.get("name") == mon.name):
            lines.append(f"Снимка этого монитора не было — координаты считала по его "
                         f"физическим пикселям {space.img_w}×{space.img_h} и сетке "
                         f"{space.cell} пикс.")
        lines += [w for w in [swarn, *warns] if w]
        return _text("\n".join(lines))

    def clear(self, _args: dict) -> dict:
        r = self.client.request({"op": "clear"})
        if r is None:
            return _text("Оверлей и так не показан.")
        return _text("Убрала всё с экрана." if r.get("was_visible") else "На экране ничего не было.")

    def call(self, name: str, args: dict) -> dict:
        if name == "snapshot":
            return self.snapshot(args)
        if name == "point":
            return self.point(args)
        if name == "clear":
            return self.clear(args)
        return _text(f"нет инструмента {name}", True)

    def shutdown(self) -> None:
        """Выход сервера: свои снимки удалить, свои фигуры убрать."""
        self.snap.cleanup()
        if self.showed:
            self.client.request({"op": "clear"})

    # --- JSON-RPC ---
    def handle(self, req: dict):
        method = req.get("method")
        params = req.get("params") or {}
        if method == "initialize":
            return {"protocolVersion": params.get("protocolVersion") or PROTOCOL,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "point-overlay", "version": "1.0.0"}}
        if method == "tools/list":
            return {"tools": TOOLS}
        if method == "ping":
            return {}
        if method == "tools/call":
            args = params.get("arguments") or {}
            if not isinstance(args, dict):
                args = {}
            return self.call(str(params.get("name", "")), args)
        raise KeyError(method)

    def respond(self, line: str) -> str | None:
        line = line.strip()
        if not line:
            return None
        try:
            req = json.loads(line)
        except ValueError:
            return None
        if not isinstance(req, dict) or "id" not in req:      # уведомление — без ответа
            return None
        try:
            resp = {"jsonrpc": "2.0", "id": req["id"], "result": self.handle(req)}
        except KeyError:
            resp = {"jsonrpc": "2.0", "id": req["id"],
                    "error": {"code": -32601, "message": f"нет метода {req.get('method')}"}}
        except Exception as e:  # noqa: BLE001
            resp = {"jsonrpc": "2.0", "id": req["id"], "error": {"code": -32603, "message": str(e)}}
        return json.dumps(resp, ensure_ascii=False)


def fix_env(env=os.environ) -> None:
    """MCP-серверу окружение могут передать урезанным: найти Wayland самим."""
    rt = env.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    env.setdefault("XDG_RUNTIME_DIR", rt)
    if not env.get("WAYLAND_DISPLAY"):
        try:
            socks = sorted(p.name for p in Path(rt).glob("wayland-[0-9]*")
                           if not p.name.endswith(".lock"))
        except OSError:
            socks = []
        if socks:
            env["WAYLAND_DISPLAY"] = socks[0]


def main() -> None:
    try:
        os.nice(max(0, 10 - os.nice(0)))    # низкий приоритет; grim и tesseract — ещё ниже (19)
    except OSError:
        pass
    os.umask(0o077)
    fix_env()

    def _term(*_a):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, _term)
    signal.signal(signal.SIGHUP, _term)
    server = Server()
    server.snap.cleanup()                 # забытые снимки прошлого запуска (если его убили)
    try:
        for line in sys.stdin:
            out = server.respond(line)
            if out is not None:
                sys.stdout.write(out + "\n")
                sys.stdout.flush()
    finally:
        server.shutdown()


if __name__ == "__main__":
    main()
