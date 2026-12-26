"""MCP-инструменты модуля hands. Имеют доступ ко всем окнам сеанса."""

from __future__ import annotations

import json
import os
import select
import sys

import hands as H

PROTOCOL = "2025-06-18"
VERSION = "1.0.3"

_PT = {"type": "integer", "description": "Координата экрана (из hands_look или hands_find)."}
_REGION = {"type": "array", "items": {"type": "integer"}, "minItems": 4, "maxItems": 4,
           "description": "Область экрана: x, y, ширина, высота."}
_MONITOR = {"type": "string",
            "description": "Имя монитора (DP-2, eDP-1, HDMI-A-2 — см. hands_status) или all. "
                           "Без этого — её окно."}

TOOLS = [
    {
        "name": "hands_status",
        "description": (
            "Можно ли сейчас пользоваться мышью и клавиатурой и что где: сколько секунд хозяин не "
            "трогал ввод (действовать можно только после паузы, по умолчанию 15 с), заблокирован "
            "ли экран и не идёт ли запись; какие окна открыла через hands_launch и где они на "
            "экране; какое окно в фокусе; мониторы и их координаты. Ничего не нажимает."),
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "hands_launch",
        "description": (
            "Открыть программу. app — программа из меню приложений: имя запуска (kadr, "
            "google-chrome) или её название. Для Firefox используй firefox(action=connect). url_or_file — необязательно: "
            "адрес https://… или путь к существующему файлу (не всякая программа принимает). "
            "Хозяин должен отойти от ввода (модуль сам ждёт). Возвращает, что открылось и где; "
            "дальше — hands_look без аргументов."),
        "inputSchema": {"type": "object", "properties": {
            "app": {"type": "string", "description": "Программа: kadr, google-chrome, …"},
            "url_or_file": {"type": "string",
                            "description": "Необязательно: адрес https://… или путь к файлу"},
        }, "required": ["app"]},
    },
    {
        "name": "hands_windows",
        "description": (
            "Мониторы (имена, место и размер), все окна с приложением и заголовком (какие из них "
            "запомнены как открытые ею) и окно в фокусе с его геометрией. Ничего не нажимает."),
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "hands_look",
        "description": (
            "Снимок экрана, чтобы посмотреть самой (Read с путём из ответа). По умолчанию — окно "
            "в фокусе; можно указать monitor (имя или all) или region (x, y, ширина, высота). "
            "В ответе путь и начало области: пиксель снимка (px, py) — это точка экрана "
            "(x + px, y + py)."),
        "inputSchema": {"type": "object", "properties": {
            "monitor": _MONITOR, "region": _REGION}},
    },
    {
        "name": "hands_find",
        "description": (
            "Где на экране написан этот текст: распознаёт надписи на свежем снимке и даёт "
            "координаты центра каждой — их и подставляй в hands_click. Ищи коротко и точно, как "
            "написано («Сохранить», «Cancel», «Settings»); ищет в окне в фокусе либо в заданных "
            "monitor/region. Мелкий текст может не распознаться — тогда смотри снимок "
            "hands_look."),
        "inputSchema": {"type": "object", "properties": {
            "text": {"type": "string", "description": "Слово или надпись"},
            "monitor": _MONITOR, "region": _REGION},
            "required": ["text"]},
    },
    {
        "name": "hands_click",
        "description": (
            "Щелчок мышью в точке экрана. button: left, right, middle; count 2 — двойной щелчок, "
            "3 — тройной. Хозяин должен отойти от ввода: если он тронет мышь или клавиатуру, "
            "действие оборвётся. Для веб-полей и ссылок во вкладке лучше использовать firefox "
            "(click/fill) — точнее по элементам страницы."),
        "inputSchema": {"type": "object", "properties": {
            "x": _PT, "y": _PT,
            "button": {"type": "string", "enum": ["left", "right", "middle"], "default": "left"},
            "count": {"type": "integer", "minimum": 1, "maximum": 3, "default": 1}},
            "required": ["x", "y"]},
    },
    {
        "name": "hands_type",
        "description": (
            "Напечатать текст в окно в фокусе (клавиатурный фокус должен быть в нём: сначала "
            "нажми в поле hands_click). Любые символы — русские, латиница, знаки; перевод "
            "строки — Enter (в поле ввода сообщения он его отправит). До 5000 знаков. Хозяин "
            "должен отойти от ввода: если он тронет ввод — прервётся и скажет, сколько "
            "напечатано. Для веб-полей используй fill через firefox."),
        "inputSchema": {"type": "object", "properties": {
            "text": {"type": "string", "description": "Текст"}},
            "required": ["text"]},
    },
    {
        "name": "hands_key",
        "description": (
            "Нажать клавишу или сочетание в окне в фокусе: «enter», «tab», «esc», "
            "«backspace», «delete», «space», «up», «down», «left», «right», «home», «end», "
            "«pageup», «pagedown», «insert», «f1»…«f12», одиночной символ или с модификаторами "
            "ctrl, shift, alt: «ctrl+s», «ctrl+shift+t», «alt+F4». Несколько подряд — списком: "
            "[\"ctrl+a\", \"delete\"]. Super нельзя (им управляется dwl). Хозяин должен отойти "
            "от ввода."),
        "inputSchema": {"type": "object", "properties": {
            "keys": {"anyOf": [{"type": "string"}, {"type": "array", "items": {"type": "string"}}],
                     "description": "«ctrl+s» или [\"ctrl+a\", \"delete\"]"}},
            "required": ["keys"]},
    },
    {
        "name": "hands_scroll",
        "description": (
            "Прокрутить колесом мыши в точке экрана: clicks — сколько щелчков колеса, с минусом "
            "— вверх (влево при horizontal). Хозяин должен отойти от ввода."),
        "inputSchema": {"type": "object", "properties": {
            "x": _PT, "y": _PT,
            "clicks": {"type": "integer", "minimum": -30, "maximum": 30,
                       "description": "Щелчков колеса; минус — вверх"},
            "horizontal": {"type": "boolean", "default": False}},
            "required": ["x", "y", "clicks"]},
    },
    {
        "name": "hands_drag",
        "description": (
            "Перетащить мышью из одной точки в другую (ползунок, выделение, перо). Хозяин должен "
            "отойти от ввода."),
        "inputSchema": {"type": "object", "properties": {
            "x1": _PT, "y1": _PT, "x2": _PT, "y2": _PT,
            "button": {"type": "string", "enum": ["left", "right"], "default": "left"}},
            "required": ["x1", "y1", "x2", "y2"]},
    },
    {
        "name": "hands_close",
        "description": (
            "Закрыть окно, которое сейчас в фокусе (Alt+F4, если не вышло — комбинация dwl). "
            "Хозяин должен отойти от ввода."),
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "hands_forget",
        "description": (
            "Забыть окна, запомненные как открытые ею (справка в hands_status и hands_windows). "
            "Окна при этом остаются открытыми; нажимать можно в любом окне и без этого."),
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def _text(s: str, error: bool = False) -> dict:
    return {"content": [{"type": "text", "text": s}], "isError": error}


def windows_text(w: dict) -> str:
    lines = ["Мониторы:"] + [f"  {m['name']} [{m['x']},{m['y']} {m['width']}×{m['height']}]"
                             + (" — активный" if m["active"] else "") for m in w["monitors"]]
    if w["focus"]:
        f = w["focus"]
        g = f["geom"]
        lines.append(f"В фокусе: {f['appid'] or '—'} — «{(f['title'] or '')[:80]}»"
                     + (f" [{g[0]},{g[1]} {g[2]}×{g[3]}]" if g else ""))
    else:
        lines.append("В фокусе: неизвестно")
    mine = w["mine"]
    lines.append(f"Запомнены как открытые ею ({len(mine)}):" if mine
                 else "Окон, открытых через hands_launch, нет.")
    for i, t in enumerate(w["all"], 1):
        mark = "её" if t["mine"] else "не её"
        lines.append(f"  {i}) [{mark}] {t['app_id'] or '—'} — «{(t['title'] or '')[:80]}»")
    return "\n".join(lines)


class Server:
    def __init__(self, hands: H.Hands):
        self.hands = hands

    def call(self, name: str, args: dict) -> dict:
        h = self.hands
        try:
            if name == "hands_status":
                return _text(h.status())
            if name == "hands_windows":
                return _text(windows_text(h.windows()))
            if name == "hands_look":
                return _text(h.look(args.get("monitor"), args.get("region")))
            if name == "hands_find":
                return _text(h.find(args.get("text"), args.get("monitor"), args.get("region")))
            if name == "hands_launch":
                return _text(h.launch(args.get("app"), args.get("url_or_file")))
            if name == "hands_click":
                return _text(h.click(args.get("x"), args.get("y"),
                                     args.get("button") or "left", args.get("count", 1)))
            if name == "hands_type":
                return _text(h.type_(args.get("text")))
            if name == "hands_key":
                return _text(h.key(args.get("keys")))
            if name == "hands_scroll":
                return _text(h.scroll(args.get("x"), args.get("y"), args.get("clicks"),
                                      args.get("horizontal") is True))
            if name == "hands_drag":
                return _text(h.drag(args.get("x1"), args.get("y1"), args.get("x2"), args.get("y2"),
                                    args.get("button") or "left"))
            if name == "hands_close":
                return _text(h.close())
            if name == "hands_forget":
                return _text(h.forget())
            return _text(f"нет инструмента {name}", True)
        except H.NotStarted as e:
            return {**_text(str(e), True), "structuredContent": {"heather_outcome": "not_started"}}
        except H.HandsError as e:
            return _text(str(e), True)
        except Exception as e:  # noqa: BLE001 — ничего не должно уронить сервер
            return _text(f"руки сломались: {type(e).__name__}: {e}", True)

    def handle(self, req: dict):
        method = req.get("method")
        params = req.get("params") or {}
        if not isinstance(params, dict):
            params = {}
        if method == "initialize":
            return {"protocolVersion": params.get("protocolVersion") or PROTOCOL,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "hands", "version": VERSION}}
        if method == "tools/list":
            return {"tools": TOOLS}
        if method == "ping":
            return {}
        if method == "tools/call":
            args = params.get("arguments") or {}
            return self.call(str(params.get("name", "")), args if isinstance(args, dict) else {})
        raise KeyError(method)

    def respond(self, line: str) -> str | None:
        line = line.strip()
        if not line:
            return None
        try:
            req = json.loads(line)
        except ValueError:
            return json.dumps({"jsonrpc": "2.0", "id": None,
                               "error": {"code": -32700, "message": "не JSON"}}, ensure_ascii=False)
        if not isinstance(req, dict) or "id" not in req:     # уведомление — без ответа
            return None
        try:
            resp = {"jsonrpc": "2.0", "id": req["id"], "result": self.handle(req)}
        except KeyError:
            resp = {"jsonrpc": "2.0", "id": req["id"],
                    "error": {"code": -32601, "message": "нет метода"}}
        return json.dumps(resp, ensure_ascii=False)


def serve(server: Server, stdin, stdout) -> None:
    """Цикл stdio: между вызовами слушаем композитор и устройства ввода — иначе не узнать,
    когда хозяин трогал клавиатуру, и не заметить, что её окно закрылось.
    stdin читаем сами, байтами из дескриптора: readline() через буфер TextIOWrapper забирал
    из сокета несколько строк сразу, а select смотрит только на сокет — все, кроме первой,
    оставались в буфере незамеченными (1.0.1)."""
    fd = stdin.fileno()
    pending = b""                       # начало строки, ещё без перевода
    while True:
        lines: list[bytes] = []
        try:
            r, _, _ = select.select([fd, *server.hands.fds()], [], [], 1.0)
        except (OSError, ValueError):
            break
        if fd in r:
            try:
                chunk = os.read(fd, 65536)
            except BlockingIOError:
                chunk = None
            except OSError:
                break
            if chunk == b"":
                break                   # Claude Code закрыл канал
            if chunk:
                pending += chunk
                while b"\n" in pending:
                    line, pending = pending.split(b"\n", 1)
                    lines.append(line)
        server.hands.pump(0.01)
        for line in lines:
            text = line.decode("utf-8", "replace")
            if not text.strip():
                continue
            out = server.respond(text)
            if out is not None:
                stdout.write(out + "\n")
        if lines:
            stdout.flush()


def main() -> None:
    for stream in (sys.stdin, sys.stdout):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass
    try:
        serve(Server(H.Hands()), sys.stdin, sys.stdout)
    except KeyboardInterrupt:
        pass
    finally:
        sys.stdout.flush()
        os._exit(0)          # не давать финализаторам Wayland-прокси идти после разрыва связи


if __name__ == "__main__":
    main()
