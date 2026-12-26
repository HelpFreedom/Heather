"""Управление Gear Cube через команду ~/.local/bin/gearcube (stop | start | status | rpm | pwr | dir).

Здесь — всё, что касается самого куба, без Wayland и D-Bus:
  * run_gearcube — запуск команды с таймаутом и отменой, разбор ответа платы;
  * Store        — состояние модуля (state/state.json) под flock: «остановлен нами», время
                   последней команды управления, «о молчании платы уже сказали»;
  * Journal      — журнал каждой команды (время, причина, результат) в state/journal.log;
  * Controller   — правила: не чаще одной команды управления раз в 5 с; запускать только
                   то, что остановили сами (модуль перед сном или Хизер при уходе хозяина),
                   или по словам хозяина; не запускать, пока датчик видит, что хозяина нет;
                   настройки (rpm, pwr, dir) — только в пределах из справки gearcube.

Модуль не знает адреса платы и не шлёт ей пакетов сам: всё делает gearcube.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import math
import os
import re
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path

MODULE_DIR = Path(__file__).resolve().parent
STATE_DIR = MODULE_DIR / "state"
STATE_FILE = STATE_DIR / "state.json"
JOURNAL_FILE = STATE_DIR / "journal.log"
CONFIG_FILE = MODULE_DIR / "config.json"
GEARCUBE = Path.home() / ".local" / "bin" / "gearcube"
SUBCOMMANDS = ("stop", "start", "status", "rpm", "pwr", "dir")      # и только они

# Пределы — из справки gearcube (и прошивки Mega: RPM_MIN/RPM_MAX, PWR_MIN/PWR_MAX).
RPM_MIN, RPM_MAX = 0.2, 10.0      # об/мин
PWR_MIN, PWR_MAX = 40, 200        # %; 200 — полный шаг
DIRS = (1, -1)
PARAMS = ("rpm", "pwr", "dir")
PARAM_NAMES = {"rpm": "скорость", "pwr": "сила", "dir": "направление"}

MIN_GAP = 5.0              # не чаще одной команды управления (stop/start) раз в 5 с
CMD_TIMEOUT = 7.0          # gearcube сам ждёт ответа до 6 с; +1 с на запуск python
JOURNAL_MAX = 256 * 1024   # журнал больше — обрезается до последних JOURNAL_KEEP строк
JOURNAL_KEEP = 1000

REASONS = {"away": "уход хозяина", "sleep": "сон системы", "wake": "пробуждение системы",
           "return": "хозяин вернулся", "heather": "решение Хизер", "check": "проверка",
           "status": "запрос статуса", "owner": "слова хозяина",
           "missed": "не остановлен перед сном"}

# Остановка перед сном: при сбое связи — повторы с короткими паузами, пока хватает бюджета.
SLEEP_PAUSES = (0.3, 0.5, 1.0)   # пауза после 1-й, 2-й, 3-й и дальше неудачи, с
SLEEP_MIN_TRY = 0.6              # осталось меньше — новую попытку не начинаем

PRESENCE_FRESH = 300.0     # отметка датчика о присутствии старше 5 мин — не в счёт

DEFAULT_CONFIG = {"enabled": True, "maybe_away_min": 5, "likely_away_min": 10}


# ------------------------------------------------------------------ настройки
def load_config(path: Path = CONFIG_FILE) -> dict:
    """config.json модуля. Битый или отсутствующий файл — значения по умолчанию."""
    cfg = dict(DEFAULT_CONFIG)
    try:
        data = json.loads(Path(path).read_text("utf-8"))
    except (OSError, ValueError):
        data = {}
    if isinstance(data, dict):
        if isinstance(data.get("enabled"), bool):
            cfg["enabled"] = data["enabled"]
        for key, lo, hi in (("maybe_away_min", 1, 120), ("likely_away_min", 2, 240)):
            v = data.get(key)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                cfg[key] = max(lo, min(hi, v))
    cfg["likely_away_min"] = max(cfg["likely_away_min"], cfg["maybe_away_min"])
    return cfg


# ------------------------------------------------------------------ ответ платы
@dataclass
class Reply:
    answered: bool            # плата (ESP) вообще ответила
    ok: bool                  # ответ «OK …» и код 0
    run: int | None           # run=0/1 из ответа, если есть
    text: str                 # первая строка ответа, коротко
    seconds: float = 0.0
    cancelled: bool = False
    rpm: float | None = None     # заданная скорость, об/мин
    dir: int | None = None       # направление, 1 или -1
    pwr: int | None = None       # сила, %
    now: float | None = None     # текущая скорость со знаком (идёт разгон/торможение)

    def get(self, name: str):
        return getattr(self, name) if name in PARAMS else None


_RUN_RE = re.compile(r"\brun=(\d)")
_NUM_RE = {k: re.compile(rf"\b{k}=(-?\d+(?:\.\d+)?)") for k in ("rpm", "dir", "pwr", "now")}
_TAIL_RE = re.compile(r"\s*\(отправлено пакетов:.*$")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")


def clean(text: str, limit: int = 160) -> str:
    text = _CTRL_RE.sub(" ", str(text)).strip()
    return text if len(text) <= limit else text[:limit - 1] + "…"


def parse_reply(stdout: str, stderr: str, code: int | None) -> Reply:
    """Разобрать вывод gearcube. Пример ответа платы: «OK run=1 rpm=2.50 dir=1 pwr=200 now=2.50
    (отправлено пакетов: 1, 0.0 с)»; «NOMEGA …» — ESP на связи, но Mega не отвечает;
    «Плата не ответила за 6 с …» — нет ответа. Сетевые ошибки gearcube печатает трейсбеком."""
    lines = [ln.strip() for ln in (stdout or "").splitlines() if ln.strip()]
    first = lines[0] if lines else ""
    if not first:
        err = [ln.strip() for ln in (stderr or "").splitlines() if ln.strip()]
        first = err[-1] if err else f"gearcube завершилась с кодом {code}"
    first = _TAIL_RE.sub("", first)
    m = _RUN_RE.search(first)
    head = first.split(" ", 1)[0]
    answered = bool(m) or head in ("OK", "NOMEGA", "ERR")
    ok = answered and head == "OK" and code == 0
    nums = {}
    for k, rx in _NUM_RE.items():
        mm = rx.search(first) if answered else None
        if mm:
            v = float(mm.group(1))
            nums[k] = int(v) if k in ("dir", "pwr") else v
    return Reply(answered=answered, ok=ok, run=int(m.group(1)) if m else None, text=clean(first),
                 **nums)


# ------------------------------------------------------------------ пределы настроек
def check_value(name: str, value) -> tuple[float | int, str]:
    """Проверить значение настройки по пределам из справки gearcube.
    Вернуть (значение, строка для gearcube). Вне пределов — ValueError с текстом для Хизер.
    Значения не подрезаются: что вне пределов, то отклоняется."""
    if name not in PARAMS:
        raise ValueError(f"нет такой настройки: {clean(name, 20)}")
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{PARAM_NAMES[name]}: нужно число")
    if isinstance(value, str):
        try:
            value = float(value.strip().replace(",", "."))
        except ValueError:
            raise ValueError(f"{PARAM_NAMES[name]}: нужно число, а не {clean(value, 20)!r}") from None
    if not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{PARAM_NAMES[name]}: нужно число")
    if name == "rpm":
        v = round(float(value), 2)          # плата хранит сотые доли
        if not RPM_MIN <= v <= RPM_MAX:
            raise ValueError(f"скорость {value:g} об/мин вне пределов {RPM_MIN:g}–{RPM_MAX:g}")
        return v, f"{v:.2f}".rstrip("0").rstrip(".")
    if float(value) != int(value):
        raise ValueError(f"{PARAM_NAMES[name]}: нужно целое число")
    v = int(value)
    if name == "pwr":
        if not PWR_MIN <= v <= PWR_MAX:
            raise ValueError(f"сила {v} % вне пределов {PWR_MIN}–{PWR_MAX}")
        return v, str(v)
    if v not in DIRS:
        raise ValueError(f"направление {v}: можно только 1 или -1")
    return v, str(v)


def same_value(name: str, a, b) -> bool:
    if a is None or b is None:
        return False
    return abs(a - b) < 0.006 if name == "rpm" else int(a) == int(b)


def show_value(name: str, v) -> str:
    if v is None:
        return "?"
    if name == "rpm":
        return f"{v:.2f} об/мин"
    if name == "pwr":
        return f"{v} %"
    return f"{v:+d}"


def run_gearcube(sub: str, timeout: float = CMD_TIMEOUT,
                 cancel: threading.Event | None = None, exe: Path | None = None,
                 arg=None) -> Reply:
    """Запустить `gearcube <sub> [arg]` и дождаться ответа (не дольше timeout). cancel — прервать.
    arg — только для rpm/pwr/dir и только в пределах (check_value)."""
    if sub not in SUBCOMMANDS:
        raise ValueError(f"подкоманда {sub!r} модулю не разрешена")
    argv = [str(exe or GEARCUBE), sub]
    if sub in PARAMS:
        argv.append(check_value(sub, arg)[1])
    elif arg is not None:
        raise ValueError(f"у подкоманды {sub} нет значения")
    t0 = time.monotonic()
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                start_new_session=True)
    except OSError as e:
        return Reply(False, False, None, clean(f"gearcube не запустилась: {e}"))
    reason = ""
    while True:
        try:
            out, err = proc.communicate(timeout=0.05)
            break
        except subprocess.TimeoutExpired:
            pass
        if cancel is not None and cancel.is_set():
            reason = "прервано (система засыпает)"
        elif time.monotonic() - t0 >= timeout:
            reason = f"нет ответа за {timeout:.0f} с, команда прервана"
        if reason:
            proc.kill()
            proc.communicate()
            return Reply(False, False, None, reason, time.monotonic() - t0,
                         cancelled=cancel is not None and cancel.is_set())
    r = parse_reply(out, err, proc.returncode)
    r.seconds = time.monotonic() - t0
    return r


# ------------------------------------------------------------------ состояние
class Store:
    """state.json под flock (state.lock). Короткие чтения-записи, общие для датчика и
    сервера инструментов. Пока идёт команда, замок не держится."""

    def __init__(self, path: Path = STATE_FILE):
        self.path = Path(path)
        self.lock_path = self.path.with_suffix(".lock")

    @contextlib.contextmanager
    def _locked(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def _load(self) -> dict:
        try:
            data = json.loads(self.path.read_text("utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def read(self) -> dict:
        with self._locked():
            return self._load()

    @contextlib.contextmanager
    def update(self):
        with self._locked():
            st = self._load()
            before = json.dumps(st, sort_keys=True)
            yield st
            if json.dumps(st, sort_keys=True) != before:
                tmp = self.path.with_suffix(".tmp")
                fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(st, f, ensure_ascii=False, indent=1)
                os.replace(tmp, self.path)


class Journal:
    """Одна строка на команду: время, команда, причина, результат."""

    def __init__(self, path: Path = JOURNAL_FILE, clock=time.time):
        self.path = Path(path)
        self.clock = clock

    def write(self, action: str, reason: str, result: str) -> None:
        ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.clock()))
        line = f"{ts}  {action:<7} причина: {clean(reason, 80)}  →  {clean(result, 200)}\n"
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as f:
                f.write(line)
            if self.path.stat().st_size > JOURNAL_MAX:
                self._trim()
        except OSError:
            pass

    def _trim(self) -> None:
        lines = self.path.read_text("utf-8", "replace").splitlines(keepends=True)[-JOURNAL_KEEP:]
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.writelines(lines)
        os.replace(tmp, self.path)

    def tail(self, n: int = 5) -> list[str]:
        try:
            return self.path.read_text("utf-8", "replace").splitlines()[-n:]
        except OSError:
            return []


# ------------------------------------------------------------------ правила
@dataclass
class Outcome:
    code: str        # ok | already | not_ours | away | bad | limited | silent | fail | disabled | cancelled
    text: str        # одна строка для Хизер
    reply: Reply | None = None

    @property
    def problem(self) -> bool:
        """Плата не ответила или не подтвердила команду."""
        return self.code in ("silent", "fail")


def default_wait(sec: float, cancel: threading.Event | None = None) -> None:
    """Подождать sec секунд; если cancel взведён — сразу вернуться."""
    if cancel is not None:
        cancel.wait(sec)
    else:
        time.sleep(sec)


def hhmm(ts: float | None) -> str:
    return time.strftime("%H:%M", time.localtime(ts)) if ts else "?"


class Controller:
    """Команды кубу по правилам модуля. Потокобезопасен: состояние — в Store под flock."""

    def __init__(self, runner=run_gearcube, store: Store | None = None,
                 journal: Journal | None = None, clock=time.time, wait=default_wait,
                 config=load_config):
        self.runner = runner
        self.store = store or Store()
        self.journal = journal or Journal(clock=clock)
        self.clock = clock
        self.wait = wait
        self.config = config

    # --- внутреннее
    def _run(self, sub: str, reason: str, timeout: float = CMD_TIMEOUT, cancel=None,
             note: str = "", arg=None) -> Reply:
        if sub in PARAMS:
            arg_s = check_value(sub, arg)[1]
            r = self.runner(sub, timeout=timeout, cancel=cancel, arg=arg)
            action = f"{sub} {arg_s}"
        else:
            r = self.runner(sub, timeout=timeout, cancel=cancel)
            action = sub
        why = REASONS.get(reason, reason) + (f" ({clean(note, 80)})" if note else "")
        self.journal.write(action, why,
                           f"{'OK' if r.ok else 'нет'}: {r.text} ({r.seconds:.1f} с)")
        if sub != "status":
            with self.store.update() as st:
                st["last_cmd"] = {"at": self.clock(), "cmd": action, "why": clean(why, 100),
                                  "ok": bool(r.ok)}
        self._observe(r)
        return r

    def _observe(self, r: Reply) -> None:
        """Плата ответила «OK» — снять «о проблеме уже сказали»; куб крутится — пометка «остановлен
        нами» больше не верна (его запустили), снимаем, чтобы не запустить чужую остановку."""
        if not r.answered:
            return
        with self.store.update() as st:
            if r.ok:
                st["problem_reported"] = False
            st["last_seen"] = self.clock()
            if r.run is not None:
                st["last_run"] = r.run
            if r.run == 1 and st.get("stopped_by_us"):
                st["stopped_by_us"] = False
                st["stop_reason"] = None
                self.journal.write("note", "проверка", "куб крутится — пометка «остановлен нами» снята")

    def gap_left(self) -> float:
        last = self.store.read().get("last_control")
        if not isinstance(last, (int, float)):
            return 0.0
        d = self.clock() - last
        return MIN_GAP - d if 0 <= d < MIN_GAP else 0.0

    def _reserve(self, force: bool = False) -> float:
        """Занять слот команды управления. 0 — можно; иначе сколько секунд ждать."""
        with self.store.update() as st:
            last = st.get("last_control")
            now = self.clock()
            if not force and isinstance(last, (int, float)) and 0 <= now - last < MIN_GAP:
                return MIN_GAP - (now - last)
            st["last_control"] = now
            return 0.0

    def _mark_stopped(self, reason: str) -> None:
        with self.store.update() as st:
            if not st.get("stopped_by_us"):
                st["stopped_at"] = self.clock()
                st["stop_reason"] = reason
            st["stopped_by_us"] = True

    def _clear_stopped(self) -> None:
        with self.store.update() as st:
            st["stopped_by_us"] = False
            st["stop_reason"] = None

    # --- «не остановлен перед сном»
    def sleep_failed(self) -> dict | None:
        """Флаг «перед сном куб остановить не удалось» или None."""
        f = self.store.read().get("sleep_stop_failed")
        return f if isinstance(f, dict) else None

    def mark_sleep_failed(self, why: str, tries: int = 1, maybe_running: bool = True) -> bool:
        """Поставить флаг и записать в журнал. Вернуть True, если флага до этого не было
        (новая история, а не повтор той же: плата молчит с прошлого сна)."""
        with self.store.update() as st:
            fresh = not isinstance(st.get("sleep_stop_failed"), dict)
            st["sleep_stop_failed"] = {"at": self.clock(), "why": clean(why, 160), "tries": int(tries),
                                       "maybe_running": bool(maybe_running)}
        self.journal.write("note", REASONS["sleep"],
                           f"куб НЕ остановлен перед сном ({tries} попыт.): {why}")
        return fresh

    def clear_sleep_failed(self, how: str) -> bool:
        """Снять флаг (если стоял) и записать в журнал, чем кончилось."""
        with self.store.update() as st:
            had = isinstance(st.get("sleep_stop_failed"), dict)
            st.pop("sleep_stop_failed", None)
        if had:
            self.journal.write("note", REASONS["missed"], f"флаг снят: {how}")
        return had

    def missed_status(self, cancel: threading.Event | None = None) -> Reply | None:
        """После пробуждения: флаг стоит — спросить статус (ответила ли плата и крутится ли)."""
        if not self.enabled() or not self.sleep_failed():
            return None
        return self._run("status", "missed", cancel=cancel)

    def enabled(self) -> bool:
        try:
            return bool(self.config().get("enabled", True))
        except Exception:
            return True

    def state(self) -> dict:
        return self.store.read()

    def stopped_by_us(self) -> bool:
        return bool(self.store.read().get("stopped_by_us"))

    # --- присутствие хозяина: отметку пишет датчик, читают правила запуска
    def set_presence(self, away: bool, locked: bool, since: float | None) -> None:
        with self.store.update() as st:
            st["presence"] = {"away": bool(away), "locked": bool(locked),
                              "since": since if away else None, "at": self.clock()}

    def presence(self) -> dict | None:
        """Свежая отметка датчика или None (датчик молчит дольше 5 мин — не знаем)."""
        p = self.store.read().get("presence")
        if not isinstance(p, dict) or not isinstance(p.get("at"), (int, float)):
            return None
        age = self.clock() - p["at"]
        return p if -60 <= age <= PRESENCE_FRESH else None

    def owner_away(self) -> str | None:
        """Датчик видит, что хозяина нет: текст почему; иначе None."""
        p = self.presence()
        if not p or not p.get("away"):
            return None
        if p.get("locked"):
            return "экран заблокирован"
        since = p.get("since")
        if isinstance(since, (int, float)):
            return f"нет ввода с {hhmm(since)}, видео и полноэкранного окна нет"
        return "нет ввода, видео и полноэкранного окна нет"

    # --- то, что видит Хизер
    def status(self) -> Outcome:
        r = self._run("status", "status")
        st = self.store.read()
        ours = ""
        if st.get("stopped_by_us"):
            ours = (f" Остановлен нами ({REASONS.get(st.get('stop_reason'), '?')}, "
                    f"в {hhmm(st.get('stopped_at'))}) — gearcube_start его вернёт.")
        extra = self._status_extra(st)
        if not r.answered:
            return Outcome("silent", f"Плата не ответила: {r.text}.{ours}{extra}", r)
        if r.rpm is not None and r.pwr is not None and r.dir is not None:
            now = f" (сейчас {r.now:+.2f})" if r.now is not None else ""
            sets = (f" Скорость {r.rpm:.2f} об/мин{now}, сила {r.pwr} %, направление {r.dir:+d}.")
        else:
            sets = f" Плата: {r.text}."
        if not r.ok:
            sets += " Wi-Fi-плата ответила, но Mega молчит — данные могут быть старыми."
        if r.run == 1:
            return Outcome("ok", f"Куб крутится.{sets}{extra}", r)
        if r.run == 0:
            tail = ours or (" Остановлен не нами — gearcube_start запустит его, только если хозяин "
                            "сам попросит в чате (owner_said).")
            return Outcome("ok", f"Куб стоит.{sets}{tail}{extra}", r)
        return Outcome("fail", f"Плата ответила непонятно: {r.text}{extra}", r)

    def _status_extra(self, st: dict) -> str:
        parts = []
        missed = st.get("sleep_stop_failed")
        if isinstance(missed, dict):
            parts.append(f"Перед сном в {hhmm(missed.get('at'))} куб остановить не удалось "
                         f"({clean(missed.get('why'), 100)}); модуль разбирается сам: как только "
                         f"плата ответит, остановит куб, если хозяина нет, и пришлёт событие.")
        away = self.owner_away()
        if away:
            parts.append(f"Хозяина, по датчику, нет ({away}) — запускать нельзя.")
        elif self.presence():
            parts.append("Хозяин, по датчику, на месте.")
        last = st.get("last_cmd")
        if isinstance(last, dict) and isinstance(last.get("at"), (int, float)):
            parts.append(f"Последняя команда: {clean(last.get('cmd'), 20)} в {hhmm(last['at'])} "
                         f"({clean(last.get('why'), 60)}){'' if last.get('ok') else ', не подтверждена'}.")
        left = self.gap_left()
        if left > 0:
            parts.append(f"Следующая команда — через {math.ceil(left)} с.")
        parts.append(f"Пределы: скорость {RPM_MIN:g}–{RPM_MAX:g} об/мин, сила {PWR_MIN}–{PWR_MAX} %, "
                     f"направление 1 или -1.")
        return " " + " ".join(parts)

    def stop(self, reason: str = "away", note: str = "") -> Outcome:
        """Остановить, если крутится. Пометить «остановлен нами» — только если он крутился
        и плата подтвердила остановку."""
        if not self.enabled():
            return Outcome("disabled", "Модуль выключен (config.json: enabled=false) — команды не шлю.")
        left = self.gap_left()
        if left > 0:
            return Outcome("limited", f"Слишком часто: следующая команда кубу — через {left:.0f} с.")
        r = self._run("status", reason)
        if not r.answered:
            return Outcome("silent", f"Плата не ответила на запрос статуса ({r.text}) — stop не отправлен.", r)
        if r.run == 0:
            self.clear_sleep_failed("куб стоит (запрос статуса перед stop)")
            if self.stopped_by_us():
                return Outcome("already", "Куб уже стоит — его остановили мы раньше; gearcube_start вернёт.", r)
            return Outcome("already", "Куб уже стоит (остановлен не нами) — ничего не отправляю и потом "
                                      "запускать не буду.", r)
        left = self._reserve()
        if left > 0:
            return Outcome("limited", f"Слишком часто: следующая команда кубу — через {left:.0f} с.")
        r = self._run("stop", reason, note=note)
        if r.ok and r.run != 1:
            self._mark_stopped(reason)
            self.clear_sleep_failed(f"куб остановлен, причина: {REASONS.get(reason, reason)}")
            return Outcome("ok", "Куб остановлен. Вернуть его — gearcube_start (запустит с прежними "
                                 "настройками платы).", r)
        return Outcome("fail" if r.answered else "silent", f"Плата не подтвердила stop: {r.text}", r)

    def start(self, reason: str = "return", note: str = "", owner_said: bool = False) -> Outcome:
        """Запустить, только если куб сейчас стоит и (остановили его мы или хозяин сам попросил
        в чате — owner_said). Пока датчик видит, что хозяина нет, не запускать вовсе."""
        if not self.enabled():
            return Outcome("disabled", "Модуль выключен (config.json: enabled=false) — команды не шлю.")
        away = self.owner_away()
        if away:
            return Outcome("away", f"По датчику хозяина нет ({away}) — не запускаю: без него куб не "
                                   f"крутится. Жди события «вернулся».")
        if owner_said:
            if not note:
                return Outcome("bad", "owner_said: впиши в why его слова из чата — без них не запускаю.")
            reason = "owner"
        if not owner_said and not self.stopped_by_us():
            return Outcome("not_ours", "Куб остановлен не модулем и не тобой (или уже крутится) — не "
                                       "запускаю: возвращаю только то, что остановили сами. Если хозяин "
                                       "сам в чате попросил запустить — owner_said=true.")
        left = self.gap_left()
        if left > 0:
            return Outcome("limited", f"Слишком часто: следующая команда кубу — через {left:.0f} с.")
        r = self._run("status", reason)
        if not r.answered:
            return Outcome("silent", f"Плата не ответила на запрос статуса ({r.text}) — start не отправлен.", r)
        if r.run == 1:          # пометку уже сняла _observe
            return Outcome("already", "Куб уже крутится — ничего не отправляю.", r)
        if not owner_said and not self.stopped_by_us():
            return Outcome("not_ours", "Пометка «остановлен нами» снята — не запускаю.", r)
        left = self._reserve()
        if left > 0:
            return Outcome("limited", f"Слишком часто: следующая команда кубу — через {left:.0f} с.")
        r = self._run("start", reason, note=note)
        if r.ok and r.run != 0:
            self._clear_stopped()
            self.clear_sleep_failed(f"куб запущен, причина: {REASONS.get(reason, reason)}")
            return Outcome("ok", "Куб запущен с прежними настройками платы.", r)
        return Outcome("fail" if r.answered else "silent", f"Плата не подтвердила start: {r.text}", r)

    def configure(self, changes: dict, note: str = "") -> Outcome:
        """Поменять настройки (rpm, pwr, dir) — одна команда Хизер, один слот лимита 5 с.
        Куб от этого не запускается и не останавливается. Значения — строго в пределах."""
        if not self.enabled():
            return Outcome("disabled", "Модуль выключен (config.json: enabled=false) — команды не шлю.")
        if not isinstance(changes, dict) or not changes:
            return Outcome("bad", "Не указано, что менять: rpm, pwr или dir.")
        want: dict = {}
        try:
            for k, v in changes.items():
                want[k] = check_value(k, v)[0]
        except ValueError as e:
            return Outcome("bad", f"Не меняю: {e}.")
        if not note:
            return Outcome("bad", "Укажи why — почему меняешь (это пишется в журнал).")
        left = self.gap_left()
        if left > 0:
            return Outcome("limited", f"Слишком часто: следующая команда кубу — через {math.ceil(left)} с.")
        r = self._run("status", "heather", note=note)
        if not r.answered:
            return Outcome("silent", f"Плата не ответила на запрос статуса ({r.text}) — ничего не меняю.", r)
        if not r.ok:
            return Outcome("fail", f"Wi-Fi-плата ответила, но мотор-плата (Mega) молчит ({r.text}) — "
                                   f"ничего не меняю.", r)
        todo = [k for k in PARAMS if k in want and not same_value(k, r.get(k), want[k])]
        if not todo:
            same = ", ".join(f"{PARAM_NAMES[k]} {show_value(k, want[k])}" for k in PARAMS if k in want)
            return Outcome("already", f"Уже так: {same}. Ничего не отправляю.", r)
        # Сила вверх — до скорости, сила вниз — после: на переходе мотору хватает силы.
        if "pwr" in todo:
            todo.remove("pwr")
            down = r.pwr is not None and want["pwr"] < r.pwr
            todo.insert(todo.index("rpm") + 1 if down and "rpm" in todo else 0, "pwr")
        left = self._reserve()
        if left > 0:
            return Outcome("limited", f"Слишком часто: следующая команда кубу — через {math.ceil(left)} с.")
        before, done = r, []
        for k in todo:
            r = self._run(k, "heather", note=note, arg=want[k])
            if not (r.ok and same_value(k, r.get(k), want[k])):
                got = (f"плата ответила {PARAM_NAMES[k]} {show_value(k, r.get(k))}" if r.ok
                       else r.text)
                head = ("Сделано: " + ", ".join(done) + ". ") if done else ""
                return Outcome("fail" if r.answered else "silent",
                               f"{head}Плата не подтвердила {PARAM_NAMES[k]} "
                               f"{show_value(k, want[k])}: {got}.", r)
            done.append(f"{PARAM_NAMES[k]} {show_value(k, before.get(k))} → {show_value(k, want[k])}")
        state = {1: " Куб крутится.", 0: " Куб стоит — от этого он не запустится."}.get(r.run, "")
        return Outcome("ok", "Готово: " + ", ".join(done) + "." + state, r)

    # --- жёсткая часть: сон и пробуждение
    def sleep_stop(self, deadline: float, cancel=None, on_fail=None) -> Outcome:
        """Перед сном: статус (до 2,5 с) → если крутится, stop (до 6 с, но не позже deadline).
        Лимит 5 с не действует: остановка перед сном важнее; время команды записывается.

        Сбой связи (плата не ответила, Wi-Fi пропал, плата не подтвердила) — новые попытки
        с короткими паузами (SLEEP_PAUSES), пока до deadline остаётся хотя бы SLEEP_MIN_TRY.
        После первой неудачи вызывается on_fail(outcome, maybe_running, fresh) — датчик сразу
        шлёт Хизер тревогу (не ждёт конца попыток). Не удалось совсем — флаг
        «не остановлен перед сном» в state.json и строка в журнале."""
        if not self.enabled():
            return Outcome("disabled", "модуль выключен")
        st = self.store.read()
        maybe_running = st.get("last_run") != 0          # по последнему ответу платы куб не стоял
        fresh = not isinstance(st.get("sleep_stop_failed"), dict)
        tries = 0
        while True:
            tries += 1
            out = self._sleep_stop_once(deadline, cancel)
            if not out.problem:
                break
            if tries == 1 and on_fail is not None:
                try:
                    on_fail(out, maybe_running, fresh)
                except Exception:        # тревога не должна мешать попыткам
                    pass
            if cancel is not None and cancel.is_set():
                break
            pause = SLEEP_PAUSES[min(tries, len(SLEEP_PAUSES)) - 1]
            if deadline - self.clock() - pause < SLEEP_MIN_TRY:
                break
            self.wait(pause, cancel)
        if out.problem:
            self.mark_sleep_failed(out.text, tries, maybe_running)
            out.text = f"{out.text} (попыток: {tries})"
            return out
        if tries > 1:
            out.text = f"{out.text} (с {tries}-й попытки)"
        self.clear_sleep_failed(f"перед сном: {out.text}")
        return out

    def _sleep_stop_once(self, deadline: float, cancel=None) -> Outcome:
        budget = deadline - self.clock()
        r = self._run("status", "sleep", timeout=max(0.5, min(2.5, budget - 0.5)), cancel=cancel)
        if not r.answered:
            return Outcome("silent", f"плата не ответила на запрос статуса: {r.text}", r)
        if r.run == 0:
            return Outcome("already", "куб уже стоял", r)
        self._reserve(force=True)
        budget = deadline - self.clock()
        r = self._run("stop", "sleep", timeout=max(0.5, min(6.0, budget)), cancel=cancel)
        if r.ok and r.run != 1:
            self._mark_stopped("sleep")
            return Outcome("ok", "куб остановлен перед сном", r)
        return Outcome("fail" if r.answered else "silent", f"плата не подтвердила stop: {r.text}", r)

    def wake_start(self, cancel: threading.Event | None = None, attempts: int = 3) -> Outcome:
        """После пробуждения: если куб остановили мы — start, до attempts попыток, не чаще раза
        в 5 с. Статус не спрашиваем: пока машина спала, его никто не мог запустить через нас."""
        if not self.enabled():
            return Outcome("disabled", "модуль выключен")
        if not self.stopped_by_us():
            return Outcome("not_ours", "куб останавливали не мы — не запускаю")
        last: Reply | None = None
        for i in range(attempts):
            while True:
                if cancel is not None and cancel.is_set():
                    return Outcome("cancelled", "система снова засыпает", last)
                left = self._reserve()
                if left <= 0:
                    break
                self.wait(min(left, 0.5), cancel)
            last = self._run("start", "wake", cancel=cancel)
            if last.cancelled:
                return Outcome("cancelled", "система снова засыпает", last)
            if last.ok and last.run != 0:
                self._clear_stopped()
                self.clear_sleep_failed("куб запущен после пробуждения")
                return Outcome("ok", f"куб запущен (попытка {i + 1})", last)
            if i + 1 < attempts:
                self.wait(2.0, cancel)
        return Outcome("fail" if last and last.answered else "silent",
                       f"куб не запустился за {attempts} попытки: "
                       f"{last.text if last else '?'}", last)

    def problem_latch(self) -> bool:
        """Плата молчит или не подтверждает: True, если Хизер об этом ещё не говорили (и
        запомнить, что сказали). Снова скажем только после того, как плата ответит «OK»."""
        with self.store.update() as st:
            if st.get("problem_reported"):
                return False
            st["problem_reported"] = True
            return True
