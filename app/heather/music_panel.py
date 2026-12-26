"""Панель плеера под окном чата: что играет и кнопки модуля music-player.

Что играет — из state/now.json модуля: модуль пишет его атомарно (временный файл и rename)
при каждом событии и раз в секунду, пока что-то играет. Демон читает файл, только пока открыт
чат: по событию папки (Gio.FileMonitor) и раз в секунду по таймеру. Таймер же ловит
устаревание: updated_at старше STALE_AFTER при playing — музыка не идёт (модуль упал, система
спала), панель прячется. Нет файла, битый файл, модуль выключен — панели нет.

Кнопки — `python3 tools.py --ui <op>` в рабочем потоке, без оболочки, с тайм-аутом; op — строго
из белого списка. Команды идут по одной: пока выполняется одна, другие отклоняются (окно и так
не шлёт вторую, пока не пришёл ответ), а громкость запоминается и уходит последним значением
сразу после текущей команды — колесо мыши не плодит процессы.

Всё, кроме рабочего потока, — в главном потоке GTK. Ответ потока возвращается туда через
idle_add.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable

from . import config

log = logging.getLogger("heather.music")

MODULE = "music-player"
MODULE_DIR = config.MODULES / MODULE
NOW_FILE = "now.json"
STALE_AFTER = 5.0          # с: снимок «играет» старше этого — музыка не идёт
WAIT_STALE_AFTER = 25.0    # mpv может проверять запуск дорожки до 18 с под замком
CMD_TIMEOUT = 5.0          # с: столько ждём tools.py --ui
TICK_MS = 1000             # опрос файла, пока открыт чат
MAX_VOLUME = 80
MAX_NOW_BYTES = 64 * 1024  # now.json — меньше килобайта; больше — не он
CLOCK_JUMP = 30.0          # с: «старее показанного» только в этих пределах (иначе часы прыгнули)

OPS = frozenset({"status", "pause", "resume", "toggle", "next", "prev", "like", "dislike", "stop"})
_VOLUME_RE = re.compile(r"volume=([0-9]{1,2})")     # только ASCII: \d пропускает «٤٥»
_DUCK_RE = re.compile(r"duck_level=([0-9]{1,3})")   # music-player 1.8.0: музыка на фоне её голоса, %
SLIDERS = ("volume=", "duck_level=")                 # ползунки: в очереди — только последнее значение
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")


def check_op(op) -> str | None:
    """Команда панели → она же (громкость — volume=N, 0–80; приглушение на её голос —
    duck_level=N, 0–100), или None, если её нет в списке."""
    if not isinstance(op, str):
        return None
    if op in OPS:
        return op
    m = _VOLUME_RE.fullmatch(op)
    if m and 0 <= int(m.group(1)) <= MAX_VOLUME:
        return f"volume={int(m.group(1))}"
    m = _DUCK_RE.fullmatch(op)
    if m and 0 <= int(m.group(1)) <= 100:
        return f"duck_level={int(m.group(1))}"
    return None


def _num(v) -> float | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    v = float(v)
    return v if math.isfinite(v) else None


def _text(v, limit: int) -> str:
    if not isinstance(v, str):
        return ""
    return " ".join(_CTRL_RE.sub(" ", v).split())[:limit]


def panel_state(d, now: float) -> dict | None:
    """Снимок из now.json (или из ответа tools.py --ui) → состояние панели; None — панель скрыта.

    Видна при воспроизведении, паузе и ожидании в активном сеансе радио.
    Поля проверяются по типам: окно получает только ожидаемое."""
    if not isinstance(d, dict):
        return None
    playing = d.get("playing") is True
    radio = d.get("radio") is True
    loading = d.get("loading") is True
    waiting = radio and d.get("playing") is False and (d.get("radio_waiting") is True or loading)
    if not (playing or waiting):
        return None
    upd = _num(d.get("updated_at"))
    if upd is None or now - upd > (WAIT_STALE_AFTER if radio and (waiting or loading) else STALE_AFTER):
        return None
    pos = max(0.0, _num(d.get("position")) or 0.0)
    dur = _num(d.get("duration"))
    vol = _num(d.get("volume"))
    sleep = _num(d.get("sleep_minutes_left"))
    duck = _num(d.get("duck_level"))
    queue = _num(d.get("queue_length"))
    retry = _num(d.get("radio_retry_seconds"))
    signal = d.get("my_signal")
    paused = playing and d.get("paused") is True
    return {
        "playing": playing,
        "radio_waiting": waiting,
        "radio_retry_seconds": int(max(0, retry or 0)) if waiting else 0,
        "radio_note": (_text(d.get("radio_note"), 300) or None) if waiting else None,
        "paused": paused,
        # пауза не по кнопке: модуль сам продолжит (1.5.0 — звук хозяина, 1.6.0 — разговор)
        "auto_paused": paused and d.get("auto_paused") is True,
        "voice_paused": paused and d.get("voice_paused") is True,
        "title": _text(d.get("title"), 200),
        "why": _text(d.get("why"), 250),
        "artist": _text(d.get("artist"), 100),
        "position": round(pos, 1),
        "duration": round(dur, 1) if dur is not None and dur > 0 else None,
        "volume": int(min(MAX_VOLUME, max(0, round(vol)))) if vol is not None else None,
        # music-player 1.8.0: до скольки % стихает музыка, пока она говорит (у старых версий нет)
        "duck_level": int(min(100, max(0, round(duck)))) if duck is not None else None,
        "radio": radio,
        "sleep_minutes_left": int(max(0, sleep)) if sleep is not None else None,
        "my_signal": signal if signal in ("like", "dislike") else None,
        "queue_length": int(queue) if queue is not None and queue >= 0 else None,
        "has_prev": d.get("has_prev") is not False,      # нет поля — не знаем, кнопка доступна
        "loading": loading,
        "load_error": _text(d.get("load_error"), 300) or None,
        "updated_at": upd,
    }


def read_now(path: Path) -> dict | None:
    """now.json → словарь; нет файла, слишком большой, битый — None."""
    try:
        with open(path, "rb") as f:
            raw = f.read(MAX_NOW_BYTES + 1)
    except OSError:
        return None
    if len(raw) > MAX_NOW_BYTES:
        return None
    try:
        d = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    return d if isinstance(d, dict) else None


def module_enabled(module_dir: Path = MODULE_DIR) -> bool:
    """Модуль на месте и включён (state/modules.json демона)."""
    if not (module_dir / "tools.py").is_file():
        return False
    from .modules import load_state
    s = load_state().get(MODULE)
    return isinstance(s, dict) and bool(s.get("enabled"))


def run_cli(module_dir: Path, op: str, timeout: float = CMD_TIMEOUT, python: str = "python3") -> dict:
    """`python3 tools.py --ui <op>` → {"ok", "error", "state"}; state — снимок из ответа или None.
    Не бросает исключений. op уже проверен check_op (проверяем ещё раз: это граница процесса)."""
    if check_op(op) != op:
        return {"ok": False, "error": "неизвестная команда", "state": None}
    env = {k: v for k, v in os.environ.items() if k not in config.SECRET_ENV_KEYS}
    env["HEATHER_MODULE"] = MODULE
    try:
        p = subprocess.run([python, str(module_dir / "tools.py"), "--ui", op], shell=False,
                           cwd=str(module_dir), env=env, stdin=subprocess.DEVNULL,
                           capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"модуль не ответил за {timeout:g} с", "state": None}
    except OSError as e:
        return {"ok": False, "error": f"не запустился модуль: {e.strerror or e}", "state": None}
    lines = [ln for ln in p.stdout.decode("utf-8", "replace").splitlines() if ln.strip()]
    try:
        res = json.loads(lines[-1]) if lines else None
    except ValueError:
        res = None
    if not isinstance(res, dict) or not isinstance(res.get("ok"), bool):
        err = p.stderr.decode("utf-8", "replace").strip().splitlines()
        why = _text(err[-1], 160) if err else f"код выхода {p.returncode}"
        return {"ok": False, "error": f"модуль ответил непонятно ({why})", "state": None}
    ok = res["ok"]
    return {"ok": ok, "error": None if ok else (human_error(res.get("error")) or "не получилось"),
            "state": res}


_SENTENCE_RE = re.compile(r"(?<=[.!?])\s+")


def human_error(v) -> str:
    """Отказ модуля → подпись для панели: без советов Хизер («force=true»), про хозяина — на «ты»."""
    text = _text(v, 300)
    parts = [x for x in _SENTENCE_RE.split(text) if x and "force" not in x]
    text = " ".join(parts)
    for a, b in (("Хозяин сейчас слушает своё", "У тебя играет своё"),
                 ("когда его звук стихнет", "когда твой звук стихнет")):
        text = text.replace(a, b)
    return text.strip()


class MusicPanel:
    """Состояние панели для окна. Публичные методы — только из главного потока GTK."""

    def __init__(self, push: Callable[[dict], None], module_dir: Path = MODULE_DIR, *,
                 enabled: Callable[[], bool] | None = None,
                 run: Callable[[Path, str], dict] = run_cli,
                 clock: Callable[[], float] = time.time,
                 timeout_add=None, source_remove=None, idle_add=None,
                 start_thread: Callable[[Callable[[], None]], None] | None = None,
                 watch: bool = True):
        if timeout_add is None or source_remove is None or idle_add is None:
            from gi.repository import GLib
            timeout_add = timeout_add or GLib.timeout_add
            source_remove = source_remove or GLib.source_remove
            idle_add = idle_add or GLib.idle_add
        self.push = push
        self.dir = Path(module_dir)
        self.file = self.dir / "state" / NOW_FILE
        self._enabled = enabled or (lambda: module_enabled(self.dir))
        self._run = run
        self._clock = clock
        self._timeout_add, self._source_remove, self._idle_add = timeout_add, source_remove, idle_add
        self._start_thread = start_thread or (
            lambda fn: threading.Thread(target=fn, name="music-cmd", daemon=True).start())
        self._watch = watch
        self.active = False
        self._timer = 0
        self._monitor = None
        self._stat_key = None          # (mtime_ns, size, ino) прочитанного now.json
        self._raw: dict | None = None  # последний прочитанный снимок из файла
        self._shown: dict | None = None
        self._pushed = False           # окно уже получило хоть одно состояние
        self._shown_upd = 0.0          # updated_at самого свежего принятого снимка
        self.busy: str | None = None   # выполняемая команда
        # ползунки (громкость, приглушение): пока идёт команда — по последнему значению каждого
        self._pending: dict[str, str] = {}

    # ------------------------------------------------------------ чат открыт / закрыт
    def set_active(self, on: bool) -> None:
        """Чат открыт — следим за файлом и сразу показываем свежее; закрыт — перестаём.
        Окну при закрытии ничего не шлём: панель уходит вместе с чатом, а если сразу
        спрятать её, чат вырастет посреди своей анимации закрытия."""
        if on and not self.active:
            self.active = True
            self._start_monitor()
            self._timer = self._timeout_add(TICK_MS, self._tick)
            self._stat_key = None
            self.refresh(force=True)
        elif not on and self.active:
            self.active = False
            if self._timer:
                self._source_remove(self._timer)
                self._timer = 0
            self._stop_monitor()

    def reset(self) -> None:
        """Окно перезагрузилось (страница заново) — показать всё ещё раз."""
        self._pushed = False
        if self.active:
            self.refresh(force=True)

    def _tick(self) -> bool:
        if not self.active:
            self._timer = 0
            return False
        try:
            self.refresh()
        except Exception:  # noqa: BLE001 — таймер не должен умереть от одного сбоя
            log.exception("панель плеера: сбой обновления")
        return True

    # ------------------------------------------------------------ файл
    def refresh(self, force: bool = False) -> None:
        if not self._enabled():
            self._raw, self._stat_key = None, None
            self._show(None, force)
            return
        try:
            st = os.stat(self.file)
            key = (st.st_mtime_ns, st.st_size, st.st_ino)
        except OSError:
            key = None
        if force or key != self._stat_key:
            self._stat_key = key
            self._raw = read_now(self.file) if key else None
        self._apply(self._raw, force)

    def _apply(self, raw: dict | None, force: bool = False) -> None:
        """Снимок (из файла или из ответа команды) → окно. Снимок старее уже показанного
        (файл ещё не догнал ответ команды) не откатывает панель назад."""
        now = self._clock()
        upd = _num(raw.get("updated_at")) if isinstance(raw, dict) else None
        if upd is not None and upd < self._shown_upd and self._shown_upd - upd < CLOCK_JUMP:
            shown = self._shown
            if shown is not None and panel_state(shown, now) is None:
                shown = None               # и показанное успело устареть
            self._show(shown, force)
            return
        if upd is not None:
            self._shown_upd = upd
        self._show(panel_state(raw, now), force)

    def _show(self, state: dict | None, force: bool) -> None:
        if force or not self._pushed or state != self._shown:
            self.push({"type": "music", "state": state})
            self._pushed = True
        self._shown = state

    def _start_monitor(self) -> None:
        """Слежка за папкой state/ модуля (rename временного файла в now.json). Каждый раз
        заново: при переустановке модуля папка меняется. Не вышло — хватит таймера."""
        if not self._watch or self._monitor is not None:
            return
        try:
            from gi.repository import Gio, GLib
        except ImportError:
            return
        try:
            mon = Gio.File.new_for_path(str(self.file.parent)).monitor_directory(
                Gio.FileMonitorFlags.WATCH_MOVES, None)
        except GLib.Error as e:
            log.debug("панель плеера: не слежу за %s: %s", self.file.parent, e.message)
            return
        mon.connect("changed", self._on_changed)
        self._monitor = mon

    def _stop_monitor(self) -> None:
        if self._monitor is not None:
            self._monitor.cancel()
            self._monitor = None

    def _on_changed(self, _mon, f, other, _event) -> None:
        if not self.active:
            return
        names = {g.get_basename() for g in (f, other) if g is not None}
        if NOW_FILE in names:
            self.refresh()

    # ------------------------------------------------------------ кнопки
    def command(self, op) -> None:
        name = check_op(op)
        if name is None:
            log.warning("панель плеера: отклонена команда %r", op)
            self.push({"type": "music_result", "op": str(op)[:40], "ok": False,
                       "error": "неизвестная команда"})
            return
        if self.busy:
            kind = next((k for k in SLIDERS if name.startswith(k)), None)
            if kind:
                self._pending[kind] = name       # последнее значение уйдёт следом
            else:
                self.push({"type": "music_result", "op": name, "ok": False, "busy": True})
            return
        if not self._enabled():
            self.push({"type": "music_result", "op": name, "ok": False,
                       "error": "модуль плеера выключен или не установлен"})
            return
        self._start(name)

    def _start(self, name: str) -> None:
        self.busy = name
        t0 = time.monotonic()

        def work() -> None:
            try:
                res = self._run(self.dir, name)
            except Exception as e:  # noqa: BLE001 — ответ окну нужен всегда
                res = {"ok": False, "error": f"сбой: {type(e).__name__}", "state": None}
            self._idle_add(lambda: self._done(name, res, time.monotonic() - t0))

        self._start_thread(work)

    def _done(self, name: str, res: dict, took: float) -> bool:
        self.busy = None
        ok = res.get("ok") is True
        log.info("плеер: %s → %s (%.2f с)%s", name, "ok" if ok else "отказ", took,
                 "" if ok else f": {res.get('error')}")
        if isinstance(res.get("state"), dict):
            self._apply(res["state"])
        self.push({"type": "music_result", "op": name, "ok": ok,
                   "error": None if ok else (res.get("error") or "не получилось")})
        if self._pending:
            kind = next(iter(self._pending))
            nxt = self._pending.pop(kind)
            if self._enabled():
                self._start(nxt)
            else:
                self._pending.clear()
        return False
