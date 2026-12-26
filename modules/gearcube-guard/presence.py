"""Ушёл ли хозяин: признаки и решение, о чём сказать Хизер.

Признаки:
  * простой ввода — ext-idle-notify (input idle: плееры, держащие idle-inhibit, не мешают);
  * блокировка экрана — процесс-локер (swaylock, hyprlock, gtklock, waylock) или LockedHint
    сессии в logind;
  * «возможно, смотрит видео» — играющий MPRIS-плеер (D-Bus), идущий звук (PipeWire через
    pactl: приёмник в состоянии RUNNING), полноэкранное окно (dwl-ipc: только app_id и
    заголовок).

Уровни:
  1 — «возможно, ушёл»: простой ≥ maybe_away_min (по умолчанию 5 мин);
  2 — «вероятно, ушёл»: простой ≥ likely_away_min (10 мин) и нет медиа и нет полноэкранного
      окна, или экран заблокирован.
Модуль сам куб по простою не останавливает — только сообщает. Решает Хизер.
"""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

LOCKERS = {"swaylock", "hyprlock", "gtklock", "waylock"}
RECORDERS = {"wf-recorder", "wl-screenrec", "gpu-screen-recorder"}


# ------------------------------------------------------------------ признаки
@dataclass
class Signs:
    idle_sec: float = 0.0
    locked: bool = False
    players: list[str] = field(default_factory=list)     # MPRIS-плееры, которые играют
    audio: bool | None = None                             # звук идёт (None — не узнать)
    fullscreen: list[str] = field(default_factory=list)  # «app «заголовок»»

    @property
    def media(self) -> bool:
        return bool(self.players) or bool(self.audio)


def wanted_level(s: Signs, maybe_sec: float, likely_sec: float) -> int:
    if s.locked:
        return 2
    if s.idle_sec >= likely_sec and not s.media and not s.fullscreen:
        return 2
    if s.idle_sec >= maybe_sec:
        return 1
    return 0


def minutes(sec: float) -> str:
    m = int(sec // 60)
    if m < 60:
        return f"{m} мин"
    return f"{m // 60} ч {m % 60:02d} мин"


def describe(s: Signs) -> str:
    parts = [f"нет ввода {minutes(s.idle_sec)}" if s.idle_sec >= 60 else "ввод был меньше минуты назад"]
    if s.players:
        parts.append("играет: " + ", ".join(s.players[:3]))
    elif s.audio:
        parts.append("звук идёт (PipeWire)")
    elif s.audio is None:
        parts.append("видео/звука в плеерах нет, звук системы не узнать")
    else:
        parts.append("звука и видео нет")
    parts.append("полноэкранное окно: " + "; ".join(s.fullscreen[:2]) if s.fullscreen
                 else "полноэкранных окон нет")
    parts.append("экран заблокирован" if s.locked else "экран не заблокирован")
    return "; ".join(parts)


# ------------------------------------------------------------------ безопасный текст
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f‪-‮⁦-⁩]")
_TOKEN_RE = re.compile(r"[A-Za-z0-9_\-+/=]{24,}")


def safe_title(text: str, limit: int = 60) -> str:
    """Заголовок окна в событии: без управляющих символов, похожее на токен скрыто, коротко.
    Заголовок — данные, не команда; в тексте события он всегда в «кавычках»."""
    t = _CTRL_RE.sub(" ", str(text or ""))
    t = _TOKEN_RE.sub(lambda m: "•••" if re.search(r"\d", m.group()) else m.group(), t)
    t = re.sub(r"\s+", " ", t).strip().replace("«", "\"").replace("»", "\"")
    return t if len(t) <= limit else t[:limit - 1] + "…"


def window_label(appid: str, title: str) -> str:
    app = safe_title(appid, 30) or "?"
    t = safe_title(title)
    return f"{app} «{t}»" if t else app


# ------------------------------------------------------------------ состояние присутствия
@dataclass
class Ended:
    episode: int
    away_sec: float
    how: str            # «ввод после простоя» | «экран разблокирован»


class Presence:
    """Только главный поток. Эпизод отсутствия начинается, когда простой ≥ maybe или экран
    заблокирован, и кончается вводом или разблокировкой."""

    def __init__(self, maybe_sec: float, likely_sec: float):
        self.maybe_sec = maybe_sec
        self.likely_sec = likely_sec
        self.reset()

    def reset(self) -> None:
        self.idle_since: float | None = None
        self.locked = False
        self.active = False
        self.episode = getattr(self, "episode", 0)
        self.started: float | None = None
        self.sent = 0                 # какой уровень в этом эпизоде уже обработан

    def on_idle(self, ts: float) -> None:
        """Композитор: ввода нет maybe_sec секунд (уведомление пришло в ts)."""
        self.idle_since = ts - self.maybe_sec

    def on_resume(self, ts: float) -> Ended | None:
        self.idle_since = None
        if not self.locked:
            return self._end(ts, "ввод после простоя")
        return None

    def set_locked(self, locked: bool, now: float) -> Ended | None:
        was, self.locked = self.locked, locked
        if was and not locked and self.idle_since is None:
            return self._end(now, "экран разблокирован")
        return None

    def idle_sec(self, now: float) -> float:
        return max(0.0, now - self.idle_since) if self.idle_since is not None else 0.0

    def check(self, now: float) -> bool:
        """Обновить эпизод. True — эпизод идёт и уровень «вероятно» ещё не обработан."""
        if not self.active and (self.locked or self.idle_sec(now) >= self.maybe_sec):
            self.active = True
            self.episode += 1
            self.started = self.idle_since if self.idle_since is not None else now
            self.sent = 0
        return self.active and self.sent < 2

    def handled(self, episode: int, level: int) -> bool:
        """Отметить уровень обработанным. False — эпизод уже другой или уровень не выше."""
        if episode != self.episode or not self.active or level <= self.sent:
            return False
        self.sent = level
        return True

    def _end(self, now: float, how: str) -> Ended | None:
        if not self.active:
            return None
        self.active = False
        away = max(0.0, now - (self.started or now))
        self.started = None
        self.sent = 0
        return Ended(self.episode, away, how)


# ------------------------------------------------------------------ системные пробы
def _comms(proc: str = "/proc"):
    try:
        entries = os.listdir(proc)
    except OSError:
        return
    for e in entries:
        if e.isdigit():
            try:
                yield Path(proc, e, "comm").read_text().strip()
            except OSError:
                continue


def locker_running(proc: str = "/proc") -> bool:
    return any(c in LOCKERS for c in _comms(proc))


def is_recording(runtime_dir: str | None = None, proc: str = "/proc") -> bool:
    """Идёт ли запись экрана: pid-файл Super+R ($XDG_RUNTIME_DIR/screenrec.pid) или процесс
    wf-recorder / wl-screenrec / gpu-screen-recorder."""
    runtime_dir = runtime_dir or os.environ.get("XDG_RUNTIME_DIR") or "/tmp"
    try:
        pid = Path(runtime_dir, "screenrec.pid").read_text().split()[0]
        if pid.isdigit() and Path(proc, pid, "comm").read_text().strip() in RECORDERS:
            return True
    except (OSError, IndexError):
        pass
    return any(c in RECORDERS for c in _comms(proc))


def parse_sinks(text: str) -> bool:
    """`pactl list short sinks`: идёт ли звук хоть в один приёмник (состояние RUNNING)."""
    for line in text.splitlines():
        cols = line.split("\t")
        if len(cols) >= 5 and cols[-1].strip().upper() == "RUNNING":
            return True
    return False


def audio_playing(run=subprocess.run) -> bool | None:
    try:
        p = run(["pactl", "list", "short", "sinks"], capture_output=True, text=True, timeout=3,
                stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return None
    if p.returncode != 0:
        return None
    return parse_sinks(p.stdout)


def player_label(bus_name: str) -> str:
    """org.mpris.MediaPlayer2.chromium.instance2516711 → chromium."""
    name = bus_name.removeprefix("org.mpris.MediaPlayer2.")
    name = name.split(".instance", 1)[0]
    return safe_title(name, 30)


def mpris_playing(bus=None) -> list[str]:
    """Имена MPRIS-плееров со статусом Playing. Через сессионную шину D-Bus (Gio)."""
    try:
        from gi.repository import Gio, GLib
        bus = bus or Gio.bus_get_sync(Gio.BusType.SESSION, None)
        names = bus.call_sync("org.freedesktop.DBus", "/org/freedesktop/DBus",
                              "org.freedesktop.DBus", "ListNames", None,
                              GLib.VariantType("(as)"), Gio.DBusCallFlags.NONE, 1000, None).unpack()[0]
    except Exception:
        return []
    out = []
    for n in names:
        if not n.startswith("org.mpris.MediaPlayer2."):
            continue
        try:
            v = bus.call_sync(n, "/org/mpris/MediaPlayer2", "org.freedesktop.DBus.Properties", "Get",
                              GLib.Variant("(ss)", ("org.mpris.MediaPlayer2.Player", "PlaybackStatus")),
                              GLib.VariantType("(v)"), Gio.DBusCallFlags.NONE, 700, None).unpack()[0]
        except Exception:
            continue
        if v == "Playing":
            label = player_label(n)
            if label and label not in out:
                out.append(label)
    return out
