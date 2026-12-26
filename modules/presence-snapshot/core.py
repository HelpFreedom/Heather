"""Ядро presence-snapshot: лимиты, съёмка, кадры, журнал, сводка.

Порядок одного снимка (Snapshotter.snapshot):
  1. проверка reason/count; чистка просроченных кадров;
  2. замок state/camera.lock (два одновременных вызова камеру не делят);
  3. лимиты (state/limits.json под flock): auto — не чаще раза в 5 мин и не больше 30 в сутки,
     owner — не больше 30 вызовов в час. Вызов засчитывается до открытия камеры;
  4. v4l2.capture: открыть, сбросить первые кадры, снять, закрыть;
  5. старые кадры удаляются, новые пишутся в tmp/snap-N.jpg (права 600), уменьшенные;
  6. строка в state/journal.log: время, reason, результат открытия камеры.
Кадры удаляются через keep_sec (10 мин): таймер в процессе инструментов, плюс проверка при
каждом вызове и при запуске; при выходе сервера — все сразу.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import math
import os
import re
import threading
import time
from pathlib import Path

import imaging
import v4l2

MODULE_DIR = Path(__file__).resolve().parent
STATE_DIR = MODULE_DIR / "state"
FRAMES_DIR = MODULE_DIR / "tmp"
CONFIG_FILE = MODULE_DIR / "config.json"

DEFAULTS = {
    "device": "auto",
    "warmup_frames": 5,
    "warmup_sec": 1.0,
    "auto_max_side": 640,
    "owner_max_side": 1280,
    "auto_min_interval_sec": 300,
    "auto_per_day": 30,
    "owner_per_hour": 30,
    "owner_max_count": 5,
    "owner_interval_sec": 1.0,
    "keep_sec": 600,
    "jpeg_quality": 85,
    "capture_timeout_sec": 15,
}
# Границы для чисел из config.json: всё вне — прижимается к краю.
BOUNDS = {
    "warmup_frames": (3, 60),
    "warmup_sec": (0.0, 5.0),
    "auto_max_side": (160, 1920),
    "owner_max_side": (320, 1920),
    "auto_min_interval_sec": (60, 86400),
    "auto_per_day": (1, 48),
    "owner_per_hour": (1, 60),
    "owner_max_count": (1, 5),
    "owner_interval_sec": (0.3, 5.0),
    "keep_sec": (30, 600),               # дольше 10 минут кадры не живут никогда
    "jpeg_quality": (50, 95),
    "capture_timeout_sec": (5, 30),
}
REASONS = ("auto", "owner")
DARK = 25                               # средняя яркость ниже — «почти чёрный кадр»
JOURNAL_MAX = 64 * 1024
FRAME_RE = re.compile(r"snap-\d+\.jpg(\.tmp)?")


def load_config(path: Path = CONFIG_FILE) -> dict:
    cfg = dict(DEFAULTS)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    dev = raw.get("device")
    if isinstance(dev, str) and dev.strip():
        cfg["device"] = dev.strip()
    for key, (lo, hi) in BOUNDS.items():
        val = raw.get(key)
        if isinstance(val, bool) or not isinstance(val, (int, float)) or val != val:
            continue
        val = min(max(val, lo), hi)
        cfg[key] = int(val) if isinstance(DEFAULTS[key], int) else float(val)
    return cfg


# ---------------------------------------------------------------- мелочи


def plural(n: int, one: str, few: str, many: str) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


def frames_word(n: int) -> str:
    return f"{n} {plural(n, 'кадр', 'кадра', 'кадров')}"


def duration(sec: float) -> str:
    sec = max(0, math.ceil(sec - 1e-6))       # «через 0 с» не бывает: округляем вверх
    if sec < 60:
        return f"{sec} с"
    m, s = divmod(sec, 60)
    if m < 60:
        return f"{m} мин {s} с" if s else f"{m} мин"
    h, m = divmod(m, 60)
    return f"{h} ч {m} мин" if m else f"{h} ч"


def _private_dir(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)


@contextlib.contextmanager
def flocked(path: Path, blocking: bool = True):
    """Замок на файле; при blocking=False бросает BlockingIOError, если занят."""
    _private_dir(path.parent)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        yield
    finally:
        os.close(fd)                   # закрытие снимает flock


# ---------------------------------------------------------------- лимиты


class Limits:
    def __init__(self, cfg: dict, state_dir: Path = STATE_DIR, clock=time.time):
        self.cfg = cfg
        self.file = state_dir / "limits.json"
        self.lock = state_dir / "limits.lock"
        self.clock = clock

    def _load(self) -> dict:
        try:
            data = json.loads(self.file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        out = {}
        for key in REASONS:
            vals = data.get(key) if isinstance(data, dict) else None
            out[key] = sorted(float(v) for v in vals if isinstance(v, (int, float))
                              and not isinstance(v, bool)) if isinstance(vals, list) else []
        return out

    def _save(self, data: dict) -> None:
        tmp = self.file.with_suffix(".tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(tmp, self.file)

    def _prune(self, data: dict, now: float) -> dict:
        return {"auto": [t for t in data["auto"] if now - 2 * 86400 < t <= now + 60],
                "owner": [t for t in data["owner"] if now - 3600 < t <= now + 60]}

    @staticmethod
    def _today(ts: list[float], now: float) -> int:
        day = time.localtime(now)[:3]
        return sum(1 for t in ts if time.localtime(t)[:3] == day)

    def _info(self, data: dict, now: float) -> dict:
        auto = data["auto"]
        today = self._today(auto, now)
        interval = self.cfg["auto_min_interval_sec"]
        wait = 0.0
        if auto:                              # min: часы ушли назад — ждём не дольше интервала
            wait = min(auto[-1] + interval - now, interval)
        return {"auto_today": today,
                "auto_left": max(0, self.cfg["auto_per_day"] - today),
                "auto_wait": max(0.0, wait),
                "owner_hour": sum(1 for t in data["owner"] if now - 3600 < t <= now + 60)}

    def info(self) -> dict:
        with flocked(self.lock):
            now = self.clock()
            return self._info(self._prune(self._load(), now), now)

    def reserve(self, reason: str) -> str | None:
        """Засчитать вызов; None — можно, иначе текст отказа."""
        with flocked(self.lock):
            now = self.clock()
            data = self._prune(self._load(), now)
            info = self._info(data, now)
            if reason == "auto":
                per_day = self.cfg["auto_per_day"]
                if info["auto_left"] <= 0:
                    return (f"Отказ: сегодня уже было {per_day} auto-проверок из {per_day}. "
                            "Новые — завтра. Если хозяин сам попросит посмотреть, используй reason=\"owner\".")
                if info["auto_wait"] > 0:
                    return ("Отказ: auto-проверка не чаще раза в "
                            f"{duration(self.cfg['auto_min_interval_sec'])}. "
                            f"Следующая — через {duration(info['auto_wait'])}.")
            else:
                per_hour = self.cfg["owner_per_hour"]
                if info["owner_hour"] >= per_hour:
                    return (f"Отказ: за последний час уже {per_hour} снимков по просьбе хозяина — "
                            "похоже на зацикливание. Подожди и спроси хозяина, нужно ли ещё.")
            data[reason].append(now)
            self._save(data)
            return None


# ---------------------------------------------------------------- журнал


class Journal:
    """Только время, reason и результат открытия камеры. Никаких кадров и путей."""

    def __init__(self, state_dir: Path = STATE_DIR, clock=time.time):
        self.file = state_dir / "journal.log"
        self.clock = clock

    def write(self, reason: str, result: str) -> None:
        try:
            _private_dir(self.file.parent)
            stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.clock()))
            line = f"{stamp} {reason} {result}\n"
            if self.file.exists() and self.file.stat().st_size > JOURNAL_MAX:
                tail = self.file.read_bytes()[-JOURNAL_MAX // 2:]
                tail = tail[tail.find(b"\n") + 1:]
                self.file.write_bytes(tail)
            with open(self.file, "a", encoding="utf-8") as f:
                f.write(line)
        except OSError:
            pass                               # журнал не должен ломать снимок


# ---------------------------------------------------------------- кадры


class Frames:
    def __init__(self, folder: Path = FRAMES_DIR, keep_sec: float = 600, clock=time.time):
        self.dir = folder
        self.keep = keep_sec
        self.clock = clock
        self.lock = threading.Lock()

    def _ours(self) -> list[Path]:
        try:
            return sorted(p for p in self.dir.iterdir() if FRAME_RE.fullmatch(p.name))
        except OSError:
            return []

    def current(self) -> list[tuple[Path, float]]:
        out = []
        for p in self._ours():
            if p.name.endswith(".tmp"):
                continue
            try:
                out.append((p, p.stat().st_mtime))
            except OSError:
                pass
        return out

    def _remove(self, paths) -> int:
        n = 0
        for p in paths:
            try:
                p.unlink()
                if not p.name.endswith(".tmp"):
                    n += 1
            except OSError:
                pass
        return n

    def clear(self) -> int:
        with self.lock:
            return self._remove(self._ours())

    def cleanup(self) -> int:
        """Удалить кадры старше keep_sec и брошенные .tmp."""
        with self.lock:
            now = self.clock()
            old = []
            for p in self._ours():
                try:
                    mtime = p.stat().st_mtime
                except OSError:
                    continue
                if p.name.endswith(".tmp") or now - mtime >= self.keep or mtime > now + 60:
                    old.append(p)
            return self._remove(old)

    def next_expiry(self) -> float | None:
        """Через сколько секунд истечёт самый старый кадр (None — кадров нет)."""
        cur = self.current()
        if not cur:
            return None
        return max(0.0, min(m for _, m in cur) + self.keep - self.clock())

    def replace(self, images, quality: int) -> list[Path]:
        """Удалить прежние кадры и записать новые snap-1.jpg, snap-2.jpg…"""
        with self.lock:
            _private_dir(self.dir)
            self._remove(self._ours())
            paths = []
            for i, img in enumerate(images, 1):
                path = self.dir / f"snap-{i}.jpg"
                tmp = path.with_name(path.name + ".tmp")
                fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_CLOEXEC, 0o600)
                with os.fdopen(fd, "wb") as f:
                    img.save(f, "JPEG", quality=quality)
                now = self.clock()
                os.utime(tmp, (now, now))          # время съёмки — по тем же часам, что и чистка
                os.replace(tmp, path)
                paths.append(path)
            return paths


# ---------------------------------------------------------------- снимок


def _thread_timer(delay: float, fn):
    t = threading.Timer(delay, fn)
    t.daemon = True
    t.start()
    return t


class Snapshotter:
    def __init__(self, cfg: dict | None = None, *, state_dir: Path = STATE_DIR,
                 frames_dir: Path = FRAMES_DIR, clock=time.time, opener=v4l2.Device,
                 nodes=v4l2.list_nodes, validate=v4l2.valid_device_path,
                 mono=time.monotonic, timer=_thread_timer, holders=v4l2.holders,
                 sysfs: Path = v4l2.SYSFS):
        self.cfg = cfg if cfg is not None else load_config()
        self.state_dir = state_dir
        self.clock = clock
        self.mono = mono
        self.opener = opener
        self.nodes = nodes
        self.validate = validate
        self.holders = holders
        self.sysfs = sysfs
        self.limits = Limits(self.cfg, state_dir, clock)
        self.journal = Journal(state_dir, clock)
        self.frames = Frames(frames_dir, self.cfg["keep_sec"], clock)
        self.timer_factory = timer
        self._timer = None
        self._timer_lock = threading.Lock()

    # --- таймер удаления
    def _cancel_timer(self) -> None:
        with self._timer_lock:
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None

    def _expire(self) -> None:
        with self._timer_lock:
            self._timer = None
        try:
            self.frames.cleanup()
        finally:
            self.arm_timer(min_delay=30.0)    # кадр не удалился (права?) — не крутимся впустую

    def arm_timer(self, min_delay: float = 0.0) -> None:
        """Завести одноразовый таймер на истечение самого старого кадра (если кадры есть)."""
        delay = self.frames.next_expiry()
        self._cancel_timer()
        if delay is None:
            return
        with self._timer_lock:
            self._timer = self.timer_factory(max(delay + 0.5, min_delay), self._expire)

    def startup(self) -> None:
        self.frames.cleanup()
        self.arm_timer()

    def shutdown(self) -> None:
        self._cancel_timer()
        self.frames.clear()

    # --- инструменты
    def _camera(self) -> str:
        return v4l2.find_camera(self.cfg["device"], opener=self.opener, nodes=self.nodes,
                                validate=self.validate)

    def snapshot(self, reason, count=1) -> tuple[bool, str]:
        if reason not in REASONS:
            return False, ("reason — «auto» (твоя проверка, сидит ли хозяин за компьютером) "
                           "или «owner» (хозяин сам попросил в чате посмотреть).")
        if count is None:
            count = 1
        if isinstance(count, str) and count.strip().isdigit():
            count = int(count.strip())
        if isinstance(count, bool) or not isinstance(count, (int, float)) or count != count \
                or count != int(count):
            return False, "count — целое число кадров: 1 для auto, 1–5 для owner."
        count = int(count)
        notes = []
        if reason == "auto":
            if count != 1:
                notes.append("Для auto снимаю ровно один кадр.")
            count = 1
        else:
            top = self.cfg["owner_max_count"]
            if not 1 <= count <= top:
                count = min(max(count, 1), top)
                notes.append(f"count прижат к {count} (можно 1–{top}).")
        self.frames.cleanup()
        try:
            with flocked(self.state_dir / "camera.lock", blocking=False):
                return self._snapshot_locked(reason, count, notes)
        except BlockingIOError:
            self.journal.write(reason, "locked")
            return False, "Камера уже снимает по другому вызову. Подожди несколько секунд."

    def _snapshot_locked(self, reason: str, count: int, notes: list[str]) -> tuple[bool, str]:
        refusal = self.limits.reserve(reason)
        if refusal:
            self.journal.write(reason, "limit")
            return False, refusal
        cfg = self.cfg
        side = cfg["auto_max_side"] if reason == "auto" else cfg["owner_max_side"]
        interval = cfg["owner_interval_sec"]
        path = None
        try:
            path = self._camera()
            shots = v4l2.capture(
                path, target=side, count=count, interval=interval,
                warmup_frames=cfg["warmup_frames"], warmup_sec=cfg["warmup_sec"],
                timeout=cfg["capture_timeout_sec"] + count * interval,
                convert=imaging.convert, opener=self.opener, clock=self.mono)
        except v4l2.CameraError as e:
            self.journal.write(reason, e.kind)
            text = f"Камера не сняла: {e.message}."
            if e.kind == "busy":
                who = self._who(path)
                text += (f" Её держит: {who}." if who else "") + \
                    " Я ничего не трогала; снимок можно повторить, когда она освободится."
            return False, text
        except Exception as e:  # noqa: BLE001 — неожиданное: камера уже закрыта в capture()
            self.journal.write(reason, "error")
            return False, f"Камера не сняла: внутренняя ошибка {type(e).__name__}."
        self.journal.write(reason, "ok")
        try:
            images = [imaging.shrink(s.image, side) for s in shots]
            paths = self.frames.replace(images, cfg["jpeg_quality"])
        except Exception as e:  # noqa: BLE001
            return False, f"Кадр снят, но не сохранился: {type(e).__name__}."
        self.arm_timer()
        return True, self._report(reason, count, images, paths, notes)

    def _who(self, path: str | None) -> str:
        if not path:
            return ""
        try:
            return ", ".join(self.holders(path)[:5])
        except Exception:  # noqa: BLE001
            return ""

    def _report(self, reason, asked, images, paths, notes) -> str:
        w, h = images[0].size
        keep = duration(self.cfg["keep_sec"])
        if len(paths) == 1:
            head = f"Кадр снят ({w}×{h}). Посмотри через Read: {paths[0]}"
        else:
            head = (f"Снято {frames_word(len(paths))} ({w}×{h}, пауза ~"
                    f"{self.cfg['owner_interval_sec']:g} с). Посмотри через Read:\n"
                    + "\n".join(str(p) for p in paths))
        lines = [head]
        if len(paths) < asked:
            lines.append(f"Успела снять только {frames_word(len(paths))} из {asked}.")
        dark = [i for i, img in enumerate(images, 1) if imaging.brightness(img) < DARK]
        if dark:
            which = "Кадр" if len(images) == 1 else "Кадры " + ", ".join(map(str, dark))
            lines.append(f"{which} почти чёрный: в комнате темно или закрыта шторка камеры, "
                         "по нему не понять, есть ли хозяин.")
        lines.append(f"Кадры удалятся через {keep} или по presence_clear; следующий снимок их "
                     "перезапишет. Не копируй и не отправляй их без просьбы хозяина.")
        if reason == "auto":
            try:
                lines.append(f"Auto-проверок на сегодня осталось: {self.limits.info()['auto_left']}.")
            except OSError:
                pass
        return "\n".join(lines + notes)

    def clear(self) -> tuple[bool, str]:
        self._cancel_timer()
        n = self.frames.clear()
        return True, ("Кадров не было." if n == 0 else f"Удалено: {frames_word(n)}.")

    def status(self) -> tuple[bool, str]:
        self.frames.cleanup()
        lines = []
        if self._own_capture_running():               # камеру в этот момент не трогаем вовсе
            lines.append("Камера сейчас снимает: идёт вызов presence_snapshot.")
        else:
            try:
                path = self._camera()
            except v4l2.CameraError as e:
                lines.append(f"Камера: нет — {e.message}.")
            else:
                name = v4l2.device_name(path, self.sysfs)
                lines.append(f"Камера: {path}" + (f" ({name})." if name else "."))
                state = v4l2.probe(path, opener=self.opener)
                if state == "free":
                    lines.append("Сейчас свободна (проверка камеру не включала).")
                elif state == "busy":
                    who = self._who(path)
                    lines.append("Сейчас занята другой программой" + (f" ({who})" if who else "")
                                 + ": снимок не получится, пока она не освободит камеру.")
                elif state == "denied":
                    lines.append("Нет доступа к камере (нужна группа video).")
                elif state == "missing":
                    lines.append("Камера только что пропала.")
                else:
                    lines.append(f"Камера отвечает с ошибкой ({state}).")
        info = self.limits.info()
        cfg = self.cfg
        auto = f"Auto-проверки: сегодня осталось {info['auto_left']} из {cfg['auto_per_day']}"
        if info["auto_left"] and info["auto_wait"] > 0:
            auto += f"; следующая — через {duration(info['auto_wait'])}"
        elif info["auto_left"]:
            auto += "; следующая — можно сейчас"
        lines.append(auto + f" (не чаще раза в {duration(cfg['auto_min_interval_sec'])}).")
        lines.append(f"По просьбе хозяина (owner): за последний час {info['owner_hour']} "
                     f"из {cfg['owner_per_hour']}.")
        cur = self.frames.current()
        if cur:
            left = max(0.0, min(m for _, m in cur) + cfg["keep_sec"] - self.clock())
            lines.append(f"Кадры: {frames_word(len(cur))}, удалятся через {duration(left)}: "
                         + ", ".join(str(p) for p, _ in cur))
        else:
            lines.append("Кадров сейчас нет.")
        return True, "\n".join(lines)

    def _own_capture_running(self) -> bool:
        try:
            with flocked(self.state_dir / "camera.lock", blocking=False):
                return False
        except BlockingIOError:
            return True
