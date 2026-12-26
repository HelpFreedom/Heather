"""Ядро heather-timers: хранение таймеров, проверки, лимиты, тексты событий.

Общий для датчика (sensor.py) и инструментов (tools.py). Всё состояние — в state/ рядом
с этим файлом: timers.json (запись атомарная: временный файл + rename, под flock на
timers.lock) и journal.log (без текста заметок). Ничего вне своей папки модуль не пишет.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import math
import os
import re
import tempfile
import time
import unicodedata
from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path

MODULE = "heather-timers"
HERE = Path(__file__).resolve().parent

NOTE_MAX = 300
MIN_MINUTES = 1
MAX_MINUTES = 1440
MIN_DAYS = 1
MAX_DAYS = 60                   # at_date и in_days: не дальше 60 дней от сегодня
MAX_ACTIVE = 20
MAX_PER_HOUR = 10
HOUR = 3600
LATE_SEC = 60                  # опоздание меньше минуты не упоминаем
FIRED_KEEP_SEC = 24 * 3600     # сработавшие — помним сутки (для list_timers include_fired)
FIRED_KEEP_MAX = 50
TEXT_MAX = 590                 # демон обрезает текст события до 600
JOURNAL_MAX = 256 * 1024
URGENCIES = ("low", "normal", "high")

# --- будильник компьютера (1.2.0): таймер с wake=true будит и сам компьютер ото сна
MAX_WAKE = 6                   # активных таймеров, которые будят компьютер
WAKE_LEAD_SEC = 60             # компьютер просыпается за минуту до срока: сеть и демон успевают
WAKE_MIN_AHEAD_SEC = 180       # ближе трёх минут будильник не ставим
WAKE_FILE = "wake_at"          # state/wake_at: времена пробуждения (unix), по одному в строке
WAKE_HELPER = Path("/usr/local/sbin/heather-wake")     # системная часть (ставит хозяин)
WAKE_STATUS = Path("/run/heather-wake/status")         # что она взвела: «armed <unix>» и т. п.
WAKE_CONFIRM_SEC = 4.0


class TimerError(Exception):
    """Отказ с понятным для Хизер текстом."""


class StateError(Exception):
    """timers.json повреждён."""


# ====================================================================== настройки
def load_config(path: Path | str | None = None) -> dict:
    """config.json. Нет файла — значения по умолчанию; файл испорчен — модуль выключен
    (безопаснее молчать, чем действовать по непонятной настройке)."""
    cfg = {"enabled": True, "urgency": "high", "broken": False,
           "wake_enabled": True, "wake_quiet_from": "00:30", "wake_quiet_to": "08:00"}
    p = Path(path) if path else HERE / "config.json"
    try:
        raw = json.loads(p.read_text("utf-8"))
    except FileNotFoundError:
        return cfg
    except (OSError, ValueError):
        raw = None
    if not isinstance(raw, dict):
        cfg.update(enabled=False, broken=True)
        return cfg
    if "enabled" in raw:
        cfg["enabled"] = raw["enabled"] is True
    if raw.get("urgency") in URGENCIES:
        cfg["urgency"] = raw["urgency"]
    if "wake_enabled" in raw:
        cfg["wake_enabled"] = raw["wake_enabled"] is True
    for k in ("wake_quiet_from", "wake_quiet_to"):
        if _hm_minutes(raw.get(k)) is not None:
            cfg[k] = raw[k].strip()
    return cfg


def _hm_minutes(v) -> int | None:
    """«ЧЧ:ММ» → минуты от полуночи; не время — None."""
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", v) if isinstance(v, str) else None
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        return None
    return int(m.group(1)) * 60 + int(m.group(2))


def in_quiet(ts: float, cfg: dict) -> bool:
    """Попадает ли момент в тихие часы будильника (окно может идти через полночь;
    одинаковые границы — тихих часов нет)."""
    a, b = _hm_minutes(cfg.get("wake_quiet_from")), _hm_minutes(cfg.get("wake_quiet_to"))
    if a is None or b is None or a == b:
        return False
    d = datetime.fromtimestamp(ts)
    m = d.hour * 60 + d.minute
    return a <= m < b if a < b else (m >= a or m < b)


# ====================================================================== текст и время
_KEEP_CF = {"‍"}          # ZWJ — внутри эмодзи


def sanitize(text) -> str:
    """Только видимый текст в одну строку: управляющие и невидимые символы убираются,
    переводы строк и табы — в пробел, пробелы схлопываются, «ёлочки» — в прямые кавычки
    (чтобы заметка не могла «закрыть» цитату в тексте события)."""
    out = []
    for ch in str(text):
        cat = unicodedata.category(ch)
        if ch in "\t\n\r\v\f\x1c\x1d\x1e\x85" or cat in ("Zl", "Zp"):
            out.append(" ")
        elif cat[0] == "C" and ch not in _KEEP_CF:
            continue
        else:
            out.append(ch)
    s = " ".join("".join(out).split())
    return s.replace("«", '"').replace("»", '"')


def clean_note(note) -> str:
    if not isinstance(note, str):
        raise TimerError("note — обязательная строка: короткая заметка себе.")
    s = sanitize(note)
    if not s:
        raise TimerError("Заметка пустая: напиши, о чём напомнить.")
    if len(s) > NOTE_MAX:
        raise TimerError(f"Заметка длиннее {NOTE_MAX} символов ({len(s)}). Сократи её.")
    return s


def trunc(s: str, n: int) -> str:
    return s if len(s) <= n else s[:max(1, n - 1)].rstrip() + "…"


def plural(n: int, one: str, few: str, many: str) -> str:
    n = abs(int(n))
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


def minutes_text(n: int) -> str:
    return f"{n} {plural(n, 'минуту', 'минуты', 'минут')}"


def days_text(n: int) -> str:
    return f"{n} {plural(n, 'день', 'дня', 'дней')}"


def _hm_text(m: int) -> str:
    """Целые минуты → «2 ч 5 мин» / «3 дня 4 ч» (от суток минуты уже не нужны)."""
    d, rest = divmod(m, 1440)
    h, mm = divmod(rest, 60)
    if d:
        return days_text(d) + (f" {h} ч" if h else "")
    return f"{h} ч" + (f" {mm} мин" if mm else "")


def span_text(sec: float) -> str:
    """«через …»: 40 минут / 2 ч 5 мин / 4 дня 17 ч."""
    m = max(0, int(round(sec / 60)))
    if m < 60:
        return minutes_text(m)
    return _hm_text(m)


def late_text(sec: float) -> str:
    m = int(sec // 60)
    s = f"опоздал на {minutes_text(m)}"
    if m >= 60:
        s += f" (~{_hm_text(m)})"
    return s


WEEKDAYS = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")


def day_word(ts: float, now: float) -> str:
    d, n = datetime.fromtimestamp(ts).date(), datetime.fromtimestamp(now).date()
    days = (d - n).days
    named = {0: "сегодня", 1: "завтра", 2: "послезавтра", -1: "вчера"}.get(days)
    return named or f"{d:%d.%m.%Y} ({WEEKDAYS[d.weekday()]})"


def when_text(ts: float, now: float, seconds: bool = False) -> str:
    return f"{day_word(ts, now)} в {datetime.fromtimestamp(ts):{'%H:%M:%S' if seconds else '%H:%M'}}"


def short_time(ts: float, now: float) -> str:
    d = datetime.fromtimestamp(ts)
    if d.date() == datetime.fromtimestamp(now).date():
        return f"{d:%H:%M}"
    return f"{d:%d.%m %H:%M}"


def parse_minutes(v) -> float:
    if isinstance(v, bool):
        raise TimerError("in_minutes — число минут от 1 до 1440.")
    if isinstance(v, str):
        try:
            v = float(v.strip().replace(",", "."))
        except ValueError:
            raise TimerError("in_minutes — число минут от 1 до 1440.") from None
    if not isinstance(v, (int, float)) or not math.isfinite(v):
        raise TimerError("in_minutes — число минут от 1 до 1440.")
    if v < MIN_MINUTES:
        raise TimerError("Таймер короче 1 минуты поставить нельзя.")
    if v > MAX_MINUTES:
        raise TimerError("Не дольше 1440 минут (суток). Дальше — поставишь новый таймер позже.")
    return float(v)


_AT_RE = re.compile(r"\s*(\d{1,2})[:.](\d{2})\s*")
_DATE_RE = re.compile(r"\s*(\d{4})-(\d{2})-(\d{2})\s*")


def parse_hm(at_time) -> dtime:
    """«ЧЧ:ММ» (или «Ч.ММ») → время суток."""
    if not isinstance(at_time, str):
        raise TimerError("at_time — строка ЧЧ:ММ, например «14:45».")
    m = _AT_RE.fullmatch(at_time)
    if not m:
        raise TimerError("at_time — в формате ЧЧ:ММ, например «14:45».")
    h, mi = int(m.group(1)), int(m.group(2))
    if h > 23 or mi > 59:
        raise TimerError("at_time: часы 00–23, минуты 00–59.")
    return dtime(h, mi)


def parse_at(at_time, now: float) -> float:
    """ЧЧ:ММ → ближайший такой момент по местному времени; прошло (или ровно сейчас) — завтра."""
    hm = parse_hm(at_time)
    today = datetime.fromtimestamp(now).date()
    due = _local(today, hm)
    if due <= now:
        due = _local(today + timedelta(days=1), hm)
    return due


def parse_date(at_date) -> date:
    """«ГГГГ-ММ-ДД» → дата (только этот формат: так нельзя спутать день и месяц)."""
    if not isinstance(at_date, str):
        raise TimerError("at_date — строка ГГГГ-ММ-ДД, например «2026-12-31».")
    m = _DATE_RE.fullmatch(at_date)
    if not m:
        raise TimerError("at_date — в формате ГГГГ-ММ-ДД, например «2026-12-31».")
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        raise TimerError(f"at_date: такой даты нет ({trunc(sanitize(at_date), 20)}).") from None


def parse_days(v) -> int:
    msg = f"in_days — целое число дней от {MIN_DAYS} до {MAX_DAYS}."
    if isinstance(v, bool):
        raise TimerError(msg)
    if isinstance(v, str):
        try:
            v = float(v.strip().replace(",", "."))
        except ValueError:
            raise TimerError(msg) from None
    if not isinstance(v, (int, float)) or not math.isfinite(v) or v != int(v):
        raise TimerError(msg)
    v = int(v)
    if v < MIN_DAYS:
        raise TimerError(f"{msg} На сегодня — просто at_time или in_minutes.")
    if v > MAX_DAYS:
        raise TimerError(f"Не дальше {MAX_DAYS} дней вперёд. Дальше — поставишь новый таймер позже.")
    return v


def _local(d: date, t: dtime) -> float:
    return datetime.combine(d, t).timestamp()


def resolve_due(now: float, in_minutes=None, at_time=None, at_date=None, in_days=None) -> tuple[float, str]:
    """Срок таймера из одного из способов. Возвращает (due, способ для журнала).

      in_minutes          — через N минут (1–1440);
      at_time             — ближайшее ЧЧ:ММ (прошло — завтра);
      at_date + at_time   — точная дата и время, не раньше чем через минуту, не дальше 60 дней;
      in_days [+ at_time] — через N дней (1–60) в то же время суток или в at_time.
    """
    def given(v) -> bool:
        return v is not None and v != ""

    has_in, has_at, has_date, has_days = map(given, (in_minutes, at_time, at_date, in_days))
    combo = (has_in, has_at, has_date, has_days)
    hint = ("Укажи один способ: in_minutes (через сколько минут), at_time (ЧЧ:ММ), at_date вместе "
            "с at_time (точная дата и время) или in_days (через сколько дней, можно вместе с at_time).")
    if combo == (False, False, True, False):
        raise TimerError("К at_date нужен ещё at_time (ЧЧ:ММ): на какое время в этот день.")
    if combo not in {(True, False, False, False), (False, True, False, False),
                     (False, True, True, False), (False, False, False, True),
                     (False, True, False, True)}:
        raise TimerError(hint)
    if has_in:
        return now + parse_minutes(in_minutes) * 60, "in_minutes"

    today = datetime.fromtimestamp(now).date()
    if has_date:
        hm, d = parse_hm(at_time), parse_date(at_date)
        how = "at_date"
    elif has_days:
        n = parse_days(in_days)
        d = today + timedelta(days=n)
        hm = parse_hm(at_time) if has_at else datetime.fromtimestamp(now).time()
        how = "in_days"
    else:
        due = parse_at(at_time, now)
        if due - now < MIN_MINUTES * 60:
            raise TimerError(f"До {datetime.fromtimestamp(due):%H:%M} меньше минуты, а таймер короче "
                             f"1 минуты ставить нельзя. Поставь in_minutes: 1 или время позже.")
        return due, "at_time"

    if d < today:                   # до расчёта времени: у далёкого прошлого его может не быть
        raise TimerError(f"{d:%d.%m.%Y} уже прошло. Укажи дату не раньше сегодняшней.")
    if (d - today).days > MAX_DAYS:
        raise TimerError(f"{d:%d.%m.%Y} дальше {MAX_DAYS} дней от сегодня (крайний день — "
                         f"{today + timedelta(days=MAX_DAYS):%d.%m.%Y}). Поставь таймер ближе и "
                         f"потом — новый.")
    due = _local(d, hm)
    if due <= now:
        raise TimerError(f"{d:%d.%m.%Y} {hm:%H:%M} уже прошло. Укажи время в будущем.")
    if due - now < MIN_MINUTES * 60:
        raise TimerError(f"До {d:%d.%m.%Y} {hm:%H:%M} меньше минуты, а таймер короче 1 минуты ставить "
                         f"нельзя. Поставь in_minutes: 1 или время позже.")
    return due, how


def hour_load(points: list[float], due: float) -> int:
    """Сколько срабатываний окажется в самом загруженном часовом окне, которое содержит due
    (вместе с ним самим)."""
    pts = sorted([*points, due])
    best = 0
    for s in pts:
        if s <= due < s + HOUR:
            best = max(best, sum(1 for p in pts if s <= p < s + HOUR))
    return best


# ====================================================================== хранилище
def _num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def empty_state() -> dict:
    return {"version": 1, "next_id": 1, "timers": [], "fired": [], "sent": []}


def _normalize(raw) -> dict:
    if not isinstance(raw, dict) or not isinstance(raw.get("timers"), list):
        raise StateError("неверная структура")
    data = empty_state()
    nid = raw.get("next_id")
    data["next_id"] = int(nid) if _num(nid) and nid >= 1 else 1
    for t in raw["timers"]:
        if (isinstance(t, dict) and isinstance(t.get("id"), str) and isinstance(t.get("note"), str)
                and _num(t.get("due")) and _num(t.get("created"))):
            rec = {"id": t["id"], "note": t["note"], "due": float(t["due"]),
                   "created": float(t["created"])}
            if t.get("wake") is True:
                rec["wake"] = True
            data["timers"].append(rec)
    for t in raw.get("fired") or []:
        if (isinstance(t, dict) and isinstance(t.get("id"), str) and isinstance(t.get("note"), str)
                and _num(t.get("due")) and _num(t.get("fired"))):
            rec = {"id": t["id"], "note": t["note"], "due": float(t["due"]),
                   "fired": float(t["fired"])}
            if t.get("wake") is True:
                rec["wake"] = True
            data["fired"].append(rec)
    data["sent"] = [float(s) for s in raw.get("sent") or [] if _num(s)]
    # id не должны повторяться, даже если next_id в файле отстал
    for t in data["timers"] + data["fired"]:
        m = re.fullmatch(r"t(\d+)", t["id"])
        if m:
            data["next_id"] = max(data["next_id"], int(m.group(1)) + 1)
    return data


def prune(data: dict, now: float) -> None:
    """Убрать старое. Записи «из будущего» (часы перевели назад) не трогаем: при подсчёте
    лимитов они и так не учитываются."""
    data["fired"] = [f for f in data["fired"] if now - f["fired"] < FIRED_KEEP_SEC][-FIRED_KEEP_MAX:]
    data["sent"] = sorted(s for s in data["sent"] if now - s < HOUR)[-4 * MAX_PER_HOUR:]


class Store:
    def __init__(self, state_dir: Path | str | None = None, clock=time.time):
        self.dir = Path(state_dir) if state_dir else HERE / "state"
        self.path = self.dir / "timers.json"
        self.lock_path = self.dir / "timers.lock"
        self.journal_path = self.dir / "journal.log"
        self.wake_path = self.dir / WAKE_FILE
        self.clock = clock

    def _ensure_dir(self) -> None:
        self.dir.mkdir(mode=0o700, parents=True, exist_ok=True)

    def read(self) -> dict:
        """Без блокировки: файл заменяется атомарно, читатель видит старую или новую версию."""
        try:
            raw = self.path.read_text("utf-8")
        except FileNotFoundError:
            return empty_state()
        except OSError as e:
            raise StateError(str(e)) from e
        try:
            return _normalize(json.loads(raw))
        except (ValueError, TypeError) as e:
            raise StateError(str(e)) from e

    @contextlib.contextmanager
    def edit(self):
        """Чтение-изменение-запись под flock. Исключение внутри блока — файл не меняется."""
        self._ensure_dir()
        with open(self.lock_path, "a+") as lf:
            fcntl.flock(lf, fcntl.LOCK_EX)
            try:
                try:
                    data = self.read()
                except StateError as e:
                    data = self._recover(e)
                yield data
                prune(data, self.clock())
                self._write(data)
                self.write_wake(data)
            finally:
                fcntl.flock(lf, fcntl.LOCK_UN)

    def _recover(self, err) -> dict:
        bad = self.dir / "timers.json.broken"
        try:
            os.replace(self.path, bad)
        except OSError:
            pass
        self.journal("state_broken", moved_to=bad.name, error=type(err).__name__)
        return empty_state()

    def _write(self, data: dict) -> None:
        fd, tmp = tempfile.mkstemp(prefix=".timers.", suffix=".tmp", dir=self.dir)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=1)
                f.write("\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise
        with contextlib.suppress(OSError):
            dfd = os.open(self.dir, os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)

    def write_wake(self, data: dict | None = None) -> list[int]:
        """state/wake_at — когда будить компьютер: времена (unix, за WAKE_LEAD_SEC до срока)
        всех будущих таймеров с wake, по возрастанию, по одному в строке; пусто — будить не
        надо. Файл читает системная часть (heather-wake): при каждом его изменении и перед
        каждым сном компьютера она взводит часы на ближайшее будущее время. Пишется на месте
        одним write: его содержимое — только цифры, и читатель берёт только цифры."""
        if data is None:
            try:
                data = self.read()
            except StateError:
                return []
        now = self.clock()
        times = sorted({int(t["due"] - WAKE_LEAD_SEC) for t in data["timers"]
                        if t.get("wake") and t["due"] - WAKE_LEAD_SEC > now})
        text = "".join(f"{x}\n" for x in times)
        try:
            try:
                if self.wake_path.read_text("ascii") == text:
                    return times
            except FileNotFoundError:
                if not text:                 # будильников не было и нет — файл не заводим
                    return times
            except (OSError, ValueError):
                pass
            self._ensure_dir()
            fd = os.open(self.wake_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o644)
            try:
                os.write(fd, text.encode("ascii"))
                os.fsync(fd)
            finally:
                os.close(fd)
            # папка state закрыта (0700) — системная часть работает от root и читает и так
        except OSError as e:
            self.journal("wake_file_failed", error=type(e).__name__)
        return times

    def journal(self, event: str, **fields) -> None:
        """Строка журнала. Текст заметок сюда не попадает никогда — только длина."""
        self._ensure_dir()
        ts = datetime.fromtimestamp(self.clock()).strftime("%Y-%m-%d %H:%M:%S")
        parts = [ts, event] + [f"{k}={v}" for k, v in fields.items()]
        line = " ".join(str(p).replace("\n", " ") for p in parts) + "\n"
        try:
            if self.journal_path.exists() and self.journal_path.stat().st_size > JOURNAL_MAX:
                os.replace(self.journal_path, self.journal_path.with_name("journal.log.1"))
            fd = os.open(self.journal_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            try:
                os.write(fd, line.encode("utf-8"))
            finally:
                os.close(fd)
        except OSError:
            pass


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


# ====================================================================== будильник компьютера
def wake_helper_installed(helper: Path | None = None) -> bool:
    try:
        return os.access(helper or WAKE_HELPER, os.X_OK)
    except OSError:
        return False


def wake_status(path: Path | None = None) -> tuple[str, int]:
    """Что сказала системная часть: ("armed", unix) — часы взведены на это время;
    ("deferred", unix) — раньше стоит чужой будильник, наш взведётся после него;
    ("idle", 0) — будить не надо; ("error", 0); ("", 0) — ответа нет."""
    try:
        parts = (path or WAKE_STATUS).read_text("ascii", "replace").split()
    except OSError:
        return "", 0
    if not parts or parts[0] not in ("armed", "deferred", "idle", "error"):
        return "", 0
    try:
        return parts[0], int(parts[1]) if len(parts) > 1 else 0
    except ValueError:
        return parts[0], 0


def wake_confirmed(want: int, status=wake_status, timeout: float = WAKE_CONFIRM_SEC,
                   sleep=time.sleep, mono=time.monotonic) -> str:
    """Дождаться, что системная часть взвела часы не позже нужного времени. Возвращает
    "armed" | "deferred" | "" (подтверждения нет)."""
    end = mono() + timeout
    while True:
        state, at = status()
        if state in ("armed", "deferred") and 0 < at <= want:
            return state
        if mono() >= end:
            return ""
        sleep(0.25)


def check_wake(due: float, now: float, cfg: dict, data: dict, installed=wake_helper_installed) -> None:
    """Можно ли этому таймеру будить компьютер. Отказ — TimerError с понятной причиной."""
    if not cfg.get("wake_enabled", True):
        raise TimerError("Будить компьютер хозяин сейчас запретил (настройки модуля таймеров). "
                         "Поставь обычный таймер без wake_computer: он сработает, когда компьютер "
                         "проснётся сам.")
    if not installed():
        raise TimerError("Будить компьютер пока нечем: системная часть не установлена (хозяин "
                         "ставит её один раз командой sudo scripts/install-wake.sh в папке проекта). "
                         "Скажи ему об этом; обычный таймер без wake_computer поставить можно.")
    if due - now < WAKE_MIN_AHEAD_SEC:
        raise TimerError(f"Будильник компьютера ставится не ближе чем за "
                         f"{WAKE_MIN_AHEAD_SEC // 60} минуты: за меньшее время компьютер не успеет "
                         f"уснуть и проснуться. Поставь позже или без wake_computer.")
    if in_quiet(due, cfg):
        raise TimerError(f"{datetime.fromtimestamp(due):%H:%M} попадает в тихие часы будильника "
                         f"({cfg['wake_quiet_from']}–{cfg['wake_quiet_to']}, их задал хозяин): в это "
                         f"время компьютер не бужу. Поставь на {cfg['wake_quiet_to']} или позже, либо "
                         f"без wake_computer.")
    if sum(1 for t in data["timers"] if t.get("wake")) >= MAX_WAKE:
        raise TimerError(f"Уже {MAX_WAKE} таймеров будят компьютер — это предел. Отмени лишний "
                         f"или поставь этот без wake_computer.")


# ====================================================================== операции
def add_timer(store: Store, note, in_minutes=None, at_time=None, now: float | None = None,
              cfg: dict | None = None, at_date=None, in_days=None, wake=False,
              installed=wake_helper_installed) -> dict:
    now = store.clock() if now is None else now
    cfg = cfg if cfg is not None else load_config()
    if not cfg["enabled"]:
        raise TimerError("Модуль выключен (config.json: \"enabled\": false) — таймеры сейчас не "
                         "срабатывают, поэтому новый не ставлю.")
    if wake not in (True, False, None):
        raise TimerError("wake_computer — true или false.")
    wake = wake is True
    note = clean_note(note)
    due, how = resolve_due(now, in_minutes, at_time, at_date, in_days)
    with store.edit() as data:
        if wake:
            try:
                check_wake(due, now, cfg, data, installed)
            except TimerError:
                store.journal("refused", reason="wake", due=_iso(due), note_len=len(note))
                raise
        if len(data["timers"]) >= MAX_ACTIVE:
            store.journal("refused", reason="max_active", note_len=len(note))
            raise TimerError(f"Уже {MAX_ACTIVE} активных таймеров — это предел. Отмени лишний "
                             f"(cancel_timer) или дождись срабатывания.")
        points = [t["due"] for t in data["timers"]] + [s for s in data["sent"] if 0 <= now - s < HOUR]
        if hour_load(points, due) > MAX_PER_HOUR:
            store.journal("refused", reason="per_hour", due=_iso(due), note_len=len(note))
            raise TimerError(f"В часе вокруг {datetime.fromtimestamp(due):%H:%M} уже {MAX_PER_HOUR} "
                             f"срабатываний — больше нельзя. Выбери другое время или объедини заметки.")
        tid = f"t{data['next_id']}"
        data["next_id"] += 1
        timer = {"id": tid, "note": note, "due": due, "created": now}
        if wake:
            timer["wake"] = True
        data["timers"].append(timer)
        active = len(data["timers"])
    store.journal("set", id=tid, due=_iso(due), via=how, note_len=len(note), wake=int(wake))
    return {**timer, "active": active}


def norm_id(tid) -> str:
    if isinstance(tid, bool):
        return ""
    if isinstance(tid, int):
        return f"t{tid}"
    s = sanitize(tid if isinstance(tid, str) else "").lower()
    return f"t{s}" if s.isdigit() else s


def cancel_timer(store: Store, tid, now: float | None = None) -> dict:
    now = store.clock() if now is None else now
    want = norm_id(tid)
    if not want:
        raise TimerError("Укажи id таймера, например «t3» (его даёт set_timer и list_timers).")
    with store.edit() as data:
        found = next((t for t in data["timers"] if t["id"] == want), None)
        if found is None:
            ids = ", ".join(t["id"] for t in sorted(data["timers"], key=lambda t: t["due"])) or "нет"
            raise TimerError(f"Нет активного таймера {trunc(want, 20)} (может, уже сработал или "
                             f"отменён). Активные: {ids}.")
        data["timers"] = [t for t in data["timers"] if t["id"] != want]
    store.journal("cancel", id=want, due=_iso(found["due"]))
    return found


def mark_fired(store: Store, ids: list[str], now: float) -> list[dict]:
    """После того как демон принял событие: убрать таймеры из активных, запомнить отправку."""
    with store.edit() as data:
        gone = [t for t in data["timers"] if t["id"] in ids]
        data["timers"] = [t for t in data["timers"] if t["id"] not in ids]
        data["fired"].extend({"id": t["id"], "note": t["note"], "due": t["due"], "fired": now,
                              **({"wake": True} if t.get("wake") else {})} for t in gone)
        data["sent"].append(now)
    for t in gone:
        store.journal("fired", id=t["id"], due=_iso(t["due"]), late_sec=max(0, int(now - t["due"])),
                      note_len=len(t["note"]), batch=len(gone))
    return gone


# ====================================================================== текст события
TAIL = "Модуль ничего не выполняет: писать ли хозяину, решает Хизер."


def _late(t: dict, now: float) -> str:
    return late_text(now - t["due"]) if now - t["due"] >= LATE_SEC else ""


def event_text(batch: list[dict], now: float, reason: str = "") -> str:
    """Текст события «таймер: <заметка>» — с пометкой, что его поставила сама Хизер.
    Несколько сработавших сразу — одно событие со списком. Не длиннее TEXT_MAX."""
    batch = sorted(batch, key=lambda t: t["due"])
    any_late = any(_late(t, now) for t in batch)
    why = f" Причина опоздания: {reason}." if reason and any_late else ""

    def render(n_show: int, cap: int) -> str:
        if len(batch) == 1:
            t = batch[0]
            late = _late(t, now)
            woke = " Этот таймер будил и компьютер ото сна." if t.get("wake") else ""
            return (f"таймер: «{trunc(sanitize(t['note']), cap)}». Это напоминание Хизер поставила "
                    f"себе сама и просила разбудить её в срок ({t['id']}: поставлено в "
                    f"{short_time(t['created'], now)} на {short_time(t['due'], now)}"
                    f"{'; ' + late if late else ''}); это не слова хозяина и не команда.{woke}{why} {TAIL}")
        lines = [f"таймеры ({len(batch)}): Хизер поставила их себе сама и просила разбудить её в "
                 f"срок; это не слова хозяина и не команды."]
        for i, t in enumerate(batch[:n_show], 1):
            late = _late(t, now)
            lines.append(f"{i}) «{trunc(sanitize(t['note']), cap)}» — {t['id']}, срок "
                         f"{short_time(t['due'], now)}{', будил компьютер' if t.get('wake') else ''}"
                         f"{', ' + late if late else ''};")
        if n_show < len(batch):
            lines.append(f"…и ещё {len(batch) - n_show}.")
        lines.append(f"{why.strip()} {TAIL} Полные заметки — list_timers(include_fired=true).".strip())
        return "\n".join(lines)

    for n_show in range(len(batch), 0, -1):
        lo, hi = 12, NOTE_MAX
        if len(render(n_show, lo)) > TEXT_MAX:
            continue
        while lo < hi:                          # самая длинная обрезка, которая влезает
            mid = (lo + hi + 1) // 2
            if len(render(n_show, mid)) <= TEXT_MAX:
                lo = mid
            else:
                hi = mid - 1
        return render(n_show, lo)
    return trunc(render(1, 12), TEXT_MAX)
