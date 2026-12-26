"""Что модуль берёт у системы для контекста музыки — и только это.

  • app_id окна в фокусе на активном мониторе (протокол dwl-ipc v2, одно короткое подключение
    к композитору). Это класс приложения: «kitty», «firefox», «code». Заголовок окна модуль не
    берёт: обработчик события title не регистрируется, поэтому pywayland его просто отбрасывает,
    и в память Python текст заголовка не попадает ни в одну нашу переменную.
  • Был ли недавно ввод с клавиатуры и мыши (протокол ext-idle-notify v1, порог 3 минуты).
    Композитор сообщает только «простой начался» и «ввод вернулся» — без того, что нажато.
    Простой отслеживает сторож, пока играет музыка (одно долгое подключение), и пишет в
    state/desk.json два поля: idle и время. Без сторожа ввод считается «неизвестно».

Переписку, тексты на экране, буфер обмена, уведомления и чужие файлы модуль не читает.
"""

from __future__ import annotations

import json
import os
import re
import select
import threading
import time
from pathlib import Path

APP_RE = re.compile(r"^[A-Za-z0-9._+-]{1,64}$")
IDLE_MS = 180_000            # 3 минуты без ввода — «простой»
BEAT_SECONDS = 30.0          # сторож отмечается в desk.json не реже
BEAT_MAX_AGE = 120.0         # старше — сторожа нет, ввод «неизвестно»
RECONNECT_SECONDS = 30.0


def clean_app(app) -> str | None:
    """Только похожее на app_id: латиница, цифры, точка, дефис. Иначе — None."""
    s = str(app or "").strip()
    return s.casefold() if APP_RE.match(s) else None


def subscribe(ipc_output, box: dict) -> None:
    """Подписка на одно окно dwl-ipc: только «активен ли монитор» и app_id.
    Событие title намеренно без обработчика."""
    def on_active(_p, value):
        box["active"] = bool(value)

    def on_appid(_p, value):
        box["app"] = clean_app(value)

    ipc_output.dispatcher["active"] = on_active
    ipc_output.dispatcher["appid"] = on_appid


def pick(boxes) -> str | None:
    for b in boxes:
        if b.get("active"):
            return b.get("app")
    return None


def _query_app() -> str | None:
    from pywayland.client import Display
    from pywayland.protocol.wayland import WlOutput

    import dwl_ipc

    d = Display()
    d.connect()
    try:
        reg = d.get_registry()
        found: dict = {"outputs": []}

        def on_global(registry, gid, interface, version):
            if interface == "zdwl_ipc_manager_v2":
                found["mgr"] = registry.bind(gid, dwl_ipc.ZdwlIpcManagerV2, min(version, 2))
            elif interface == "wl_output":
                found["outputs"].append(registry.bind(gid, WlOutput, min(version, 4)))

        reg.dispatcher["global"] = on_global
        d.roundtrip()
        if "mgr" not in found:
            return None
        boxes = []
        for o in found["outputs"]:
            box: dict = {}
            subscribe(found["mgr"].get_output(o), box)
            boxes.append(box)
        d.roundtrip()
        d.roundtrip()
        return pick(boxes)
    finally:
        d.disconnect()


def active_app(timeout: float = 2.0) -> str | None:
    """app_id окна в фокусе или None (нет Wayland, нет dwl-ipc, композитор молчит)."""
    if not os.environ.get("WAYLAND_DISPLAY"):
        return None
    box: dict = {}

    def run():
        try:
            box["app"] = _query_app()
        except Exception:  # noqa: BLE001 — нет pywayland, нет композитора: просто «неизвестно»
            box["app"] = None

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(timeout)
    return box.get("app")


def input_active(path: Path, now: float | None = None) -> bool | None:
    """True — ввод был за последние 3 минуты, False — простой, None — неизвестно (сторож
    не следит или давно не отмечался)."""
    now = time.time() if now is None else now
    try:
        d = json.loads(Path(path).read_text("utf-8"))
        beat = float(d["beat"])
        idle = d["idle"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not isinstance(idle, bool) or now - beat > BEAT_MAX_AGE or beat - now > BEAT_MAX_AGE:
        return None
    return not idle


class IdleWatch(threading.Thread):
    """Поток сторожа: держит подключение ext-idle-notify и отмечает в desk.json, есть ли
    простой. Связь оборвалась (сон компьютера, перезапуск композитора) — переподключается
    через 30 с. Ничего, кроме idle и времени, не пишет."""

    def __init__(self, path: Path, idle_ms: int = IDLE_MS):
        super().__init__(daemon=True, name="idle-watch")
        self.path = Path(path)
        self.idle_ms = idle_ms
        self.idle = False
        self.stop = threading.Event()

    def _write(self) -> None:
        tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({"idle": self.idle, "beat": time.time()}, f)
            os.replace(tmp, self.path)
        except OSError:
            pass

    def _session(self) -> None:
        from pywayland.client import Display
        from pywayland.protocol.ext_idle_notify_v1 import ExtIdleNotifierV1
        from pywayland.protocol.wayland import WlSeat

        d = Display()
        d.connect()
        try:
            reg = d.get_registry()
            found: dict = {}

            def on_global(registry, gid, interface, version):
                if interface == "ext_idle_notifier_v1":
                    found["notifier"] = registry.bind(gid, ExtIdleNotifierV1, 1)
                elif interface == "wl_seat" and "seat" not in found:
                    found["seat"] = registry.bind(gid, WlSeat, min(version, 7))

            reg.dispatcher["global"] = on_global
            d.roundtrip()
            if "notifier" not in found or "seat" not in found:
                raise RuntimeError("композитор не даёт ext-idle-notify")
            n = found["notifier"].get_idle_notification(self.idle_ms, found["seat"])

            def on_idle(_p):
                self.idle = True
                self._write()

            def on_resume(_p):
                self.idle = False
                self._write()

            n.dispatcher["idled"] = on_idle
            n.dispatcher["resumed"] = on_resume
            self.idle = False          # таймер простоя у композитора начинается заново
            d.roundtrip()
            self._write()
            fd = d.get_fd()
            while not self.stop.is_set():
                d.flush()
                r, _, _ = select.select([fd], [], [], BEAT_SECONDS)
                if r and d.dispatch(block=True) == -1:
                    raise OSError("связь с композитором потеряна")
                self._write()
        finally:
            try:
                d.disconnect()
            except Exception:  # noqa: BLE001
                pass

    def run(self) -> None:
        if not os.environ.get("WAYLAND_DISPLAY"):
            return
        while not self.stop.is_set():
            try:
                self._session()
            except Exception:  # noqa: BLE001 — нет связи: «неизвестно», попробуем позже
                pass
            self.stop.wait(RECONNECT_SECONDS)
