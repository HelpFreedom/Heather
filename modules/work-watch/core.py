"""Ядро work-watch: учёт времени по приложениям, сессии и перерывы, маскирование секретов.

Здесь нет Wayland, сокетов и внешних программ — только чистая логика, чтобы её можно было
проверить тестами. Время везде — секунды Unix (time.time()), местное время — по часовому
поясу машины.
"""

from __future__ import annotations

import json
import math
import os
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
STATE_DIR = HERE / "state"
TMP_DIR = HERE / "tmp"
STATE_FILE = STATE_DIR / "work.json"

STATE_VERSION = 1
INTERVAL = 25                 # опрос активного окна, с
MAX_TICK_GAP = 90             # больше — машина спала или датчик стоял: время не зачитываем
BREAK_SEC = 5 * 60            # простой не меньше этого — перерыв
LONG_SESSION = 3 * 3600       # событие «долго без перерыва»
LONG_REPEAT = 2 * 3600        # … не чаще раза в 2 часа
NIGHT_START, NIGHT_END = 3, 6  # «глубокая ночь» — с 03:00 до 06:00
NIGHT_MIN_SEC = 60            # ночью нужна хотя бы минута активности, а не случайное касание мыши
DAY_START_HOUR = 5            # «сегодня» начинается в 05:00: ночная работа — часть прошлого дня
KEEP_DAYS = 14                # данные старше — удаляются
TITLE_LIMIT = 60              # заголовок окна обрезается до стольких символов
TITLES_PER_APP = 12
APPS_PER_DAY = 60
BREAKS_PER_DAY = 30
OTHER_APP = "(другие)"

# Плееры: время в них считается по приложению, но не как работа — фильм не «сессия без перерыва».
REST_APPS = {"mpv", "vlc", "celluloid", "io.github.celluloid_player.celluloid", "haruna",
             "org.kde.haruna", "totem", "org.gnome.totem", "smplayer", "showtime",
             "org.gnome.showtime"}


# ---------------------------------------------------------------- секреты

MASK = "[скрыто]"

_PEM = re.compile(r"-----BEGIN[A-Z0-9 ]*PRIVATE KEY-----.*?"
                  r"(?:-----END[A-Z0-9 ]*PRIVATE KEY-----|\Z)", re.S)
_KNOWN = re.compile(r"""(?x)
    (?<![A-Za-z0-9])sk-(?:ant-|proj-)?[A-Za-z0-9_\-]{16,}
  | \bgh[pousr]_[A-Za-z0-9]{20,}
  | \bgithub_pat_[A-Za-z0-9_]{20,}
  | \bglpat-[A-Za-z0-9_\-]{20,}
  | \bxox[abprs]-[A-Za-z0-9\-]{10,}
  | \b(?:AKIA|ASIA)[0-9A-Z]{16}\b
  | \bAIza[0-9A-Za-z_\-]{30,}
  | \b(?:sk|pk|rk)_(?:live|test)_[A-Za-z0-9]{16,}
  | \bhf_[A-Za-z0-9]{30,}
  | \bnpm_[A-Za-z0-9]{30,}
  | \beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}
  | (?<!\d)\d{8,10}:[A-Za-z0-9_\-]{35}(?![A-Za-z0-9_\-])
""")
_BEARER = re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/\-]{12,}=*")
_URL_CRED = re.compile(r"(\b[a-z][a-z0-9+.\-]*://[^\s:/@]+:)([^\s@/]+)(@)", re.I)
_LABELS = (r"(?:password|passwd|passphrase|pass|pwd|secret|token|api[_\-]?key|apikey|"
           r"access[_\-]?key|secret[_\-]?key|private[_\-]?key|client[_\-]?secret|"
           r"auth[_\-]?token|access[_\-]?token|refresh[_\-]?token|credentials?|"
           r"пароль|пароля|секрет|токен|ключ(?:\s+api)?|api\s+ключ)")
_KV = re.compile(rf"(?i)(\b{_LABELS}\b[\"']?\s*(?::|=>|=)\s*[\"']?)([^\s\"',;]{{3,}})")
_CLI = re.compile(r"(?i)((?<![A-Za-z0-9])--?(?:password|passwd|pass|token|secret|api[\-_]?key|"
                  r"auth[\-_]?token)[= ]+)(\S+)")
_OTP = re.compile(r"(?i)(\b(?:код\w*|code|pin|пин|otp|cvv|cvc|2fa)\b[^\n\d:=]{0,25}[:=—-]\s*)"
                  r"(\d(?:[ \-]?\d){3,7})(?!\d)")
_CARD = re.compile(r"(?<![\d\-])(?:\d[ \-]?){12,18}\d(?![\d])")
_HEX = re.compile(r"(?<![0-9A-Za-z])[0-9a-fA-F]{32,}(?![0-9A-Za-z])")
_BLOB = re.compile(r"(?<![A-Za-z0-9_+=\-])[A-Za-z0-9_+=\-]{24,}(?![A-Za-z0-9_+=\-])")


def _luhn(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        n = int(ch)
        if i % 2:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return total % 10 == 0


def _entropy(s: str) -> float:
    counts: dict[str, int] = {}
    for ch in s:
        counts[ch] = counts.get(ch, 0) + 1
    return -sum(c / len(s) * math.log2(c / len(s)) for c in counts.values())


def _card(m: re.Match) -> str:
    digits = re.sub(r"\D", "", m.group(0))
    if 13 <= len(digits) <= 19 and _luhn(digits):
        return MASK
    return m.group(0)


def _hex(m: re.Match) -> str:
    s = m.group(0)
    if re.search(r"\d", s) and re.search(r"[a-fA-F]", s):
        return MASK
    return s


def _blob(m: re.Match) -> str:
    s = m.group(0)
    classes = sum(bool(re.search(p, s)) for p in (r"[a-z]", r"[A-Z]", r"\d"))
    if classes == 3 and _entropy(s) >= 3.5:
        return MASK
    return s


def mask_secrets(text: str) -> str:
    """Скрыть в тексте то, что похоже на пароль, токен, ключ, код или номер карты.

    Лучше скрыть лишнее (хеш коммита, длинный идентификатор), чем пропустить секрет."""
    if not text:
        return ""
    text = _PEM.sub("[скрыт приватный ключ]", text)
    text = _KNOWN.sub(MASK, text)
    text = _BEARER.sub(lambda m: f"{m.group(1)} {MASK}", text)
    text = _URL_CRED.sub(lambda m: m.group(1) + MASK + m.group(3), text)
    text = _KV.sub(lambda m: m.group(1) + MASK, text)
    text = _CLI.sub(lambda m: m.group(1) + MASK, text)
    text = _OTP.sub(lambda m: m.group(1) + MASK, text)
    text = _CARD.sub(_card, text)
    text = _HEX.sub(_hex, text)
    text = _BLOB.sub(_blob, text)
    return text


_CTRL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def clean_title(title: str | None, limit: int = TITLE_LIMIT) -> str:
    """Заголовок окна для хранения: секреты скрыты (до обрезки — чтобы обрезка не оставила
    хвост токена), пробелы схлопнуты, длина не больше limit."""
    t = mask_secrets(_CTRL.sub(" ", title or ""))
    t = " ".join(t.split())
    if len(t) > limit:
        t = t[:limit - 1].rstrip() + "…"
    return t


# ---------------------------------------------------------------- время

def local(ts: float) -> datetime:
    return datetime.fromtimestamp(ts)


def logical_day(ts: float) -> str:
    """Дата «рабочего дня»: сутки начинаются в DAY_START_HOUR, а не в полночь."""
    return (local(ts) - timedelta(hours=DAY_START_HOUR)).date().isoformat()


def hhmm(ts: float) -> str:
    return local(ts).strftime("%H:%M")


def fmt_dur(sec: float) -> str:
    sec = int(max(0, sec))
    if sec < 60:
        return "меньше минуты"
    h, m = divmod(sec // 60, 60)
    if h:
        return f"{h} ч {m:02d} мин"
    return f"{m} мин"


# ---------------------------------------------------------------- состояние

def empty_state() -> dict:
    return {"version": STATE_VERSION, "days": {}, "session": {"start": None, "last_work": None},
            "last_break": None, "current": {}, "last_tick": None, "last_active": None,
            "alerts": {"long": None, "night": None}, "night": {"date": None, "sec": 0.0},
            "monitors": [], "updated": None}


def normalize(state, now: float | None = None) -> dict:
    """Привести загруженное состояние к нужному виду и выбросить дни старше KEEP_DAYS."""
    base = empty_state()
    if not isinstance(state, dict) or state.get("version") != STATE_VERSION:
        return base
    for k, v in base.items():
        if k not in state or (isinstance(v, dict) and not isinstance(state[k], dict)):
            state[k] = v
    def num(x):
        return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)

    for k in ("last_tick", "last_active", "updated"):
        if not num(state.get(k)):
            state[k] = None
    for k in ("start", "last_work"):
        if not num(state["session"].get(k)):
            state["session"][k] = None
    lb = state.get("last_break")
    if not (isinstance(lb, list) and len(lb) == 2 and all(num(x) for x in lb)):
        state["last_break"] = None
    if not num(state["night"].get("sec")):
        state["night"] = {"date": None, "sec": 0.0}
    if not isinstance(state.get("monitors"), list):
        state["monitors"] = []
    for k, v in list(state["days"].items()):
        if not isinstance(v, dict):
            del state["days"][k]
        else:
            for kk, vv in _empty_day().items():
                v.setdefault(kk, vv)
    if now is not None:
        prune(state, now)
    return state


def prune(state: dict, now: float) -> None:
    cutoff = (datetime.fromisoformat(logical_day(now)) - timedelta(days=KEEP_DAYS - 1)).date()
    for k in list(state["days"]):
        try:
            old = datetime.fromisoformat(k).date() < cutoff
        except ValueError:
            old = True
        if old:
            del state["days"][k]


def load_state(path: Path = STATE_FILE, now: float | None = None) -> dict:
    try:
        data = json.loads(Path(path).read_text("utf-8"))
    except (OSError, ValueError):
        data = None
    return normalize(data, now)


def save_state(state: dict, path: Path = STATE_FILE) -> None:
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, path)


def _empty_day() -> dict:
    return {"apps": {}, "hours": {}, "active_sec": 0.0, "switches": 0, "breaks": [],
            "first": None, "last": None}


# ---------------------------------------------------------------- учёт

@dataclass
class Sample:
    """Что в фокусе: приложение (app_id), заголовок, монитор, полноэкранное ли окно."""
    app: str
    title: str = ""
    monitor: str = ""
    fullscreen: bool = False


@dataclass
class Event:
    kind: str
    text: str
    urgency: str = "normal"


class Tracker:
    """Копит агрегаты: секунды по приложениям за день, сессию без перерыва, перерывы.

    tick() вызывается раз в INTERVAL секунд с тем, что сейчас в фокусе (или None, если
    неизвестно). on_idle()/on_resume() — сигналы простоя от композитора: «idle» приходит,
    когда ввода не было BREAK_SEC секунд, поэтому зачисленное за эти секунды откатывается."""

    def __init__(self, state: dict | None = None, now: float | None = None):
        self.state = normalize(state if state is not None else empty_state(), now)
        self.idle = False
        self._recent: list[tuple] = []     # (ts, day, hour, app, title, dt, night_date)

    # --- простой ---
    def on_idle(self, now: float) -> None:
        if self.idle:
            return
        self.idle = True
        since = now - BREAK_SEC
        keep = []
        for rec in self._recent:
            if rec[0] > since:
                self._uncredit(rec)
            else:
                keep.append(rec)
        self._recent = keep
        st = self.state
        s = st["session"]
        if s.get("last_work") is not None and s["last_work"] > since:
            s["last_work"] = max(since, s.get("start") or since)
        if st.get("last_active") is not None and st["last_active"] > since:
            st["last_active"] = since

    def on_resume(self, now: float) -> None:
        self.idle = False

    def reset_idle(self) -> None:
        """Связь с композитором потеряна — о простое ничего не знаем."""
        self.idle = False

    # --- такт ---
    def tick(self, now: float, sample: Sample | None) -> None:
        st = self.state
        last = st.get("last_tick")
        st["last_tick"] = now
        st["updated"] = now
        dt = 0.0 if last is None else now - last
        if dt < 0 or dt > MAX_TICK_GAP:
            dt = 0.0
        dt = round(min(dt, MAX_TICK_GAP), 1)
        if sample is None or self.idle:
            return
        app = (sample.app or "").strip()[:80] or "?"
        title = clean_title(sample.title)
        day_key = logical_day(now)
        day = self._day(day_key)
        st["last_active"] = now
        if day["first"] is None:
            day["first"] = now - dt
        day["last"] = now

        s = st["session"]
        rest = app.lower() in REST_APPS
        new_session = False
        if not rest:
            lw = s.get("last_work")
            if lw is None or now - lw >= BREAK_SEC:
                if lw is not None:
                    self._add_break(lw, now)
                s["start"] = now - dt
                new_session = True
            s["last_work"] = now

        cur = st.get("current") or {}
        if cur.get("app") != app or cur.get("title") != title:
            if cur.get("app"):
                day["switches"] += 1
            st["current"] = cur = {"app": app, "title": title, "since": now - dt}
        elif new_session and cur.get("since", now) < now - dt:
            cur["since"] = now - dt          # после перерыва «в этом окне» считается заново
        cur["monitor"] = sample.monitor
        cur["fullscreen"] = bool(sample.fullscreen)
        cur["seen"] = now

        if dt:
            self._credit(now, day_key, app, title, dt)
        self._recent = [r for r in self._recent if r[0] > now - BREAK_SEC - 2 * MAX_TICK_GAP]

    def _day(self, key: str) -> dict:
        days = self.state["days"]
        if key not in days:
            days[key] = _empty_day()
            prune(self.state, datetime.fromisoformat(key).timestamp()
                  + (DAY_START_HOUR + 1) * 3600)
        return days[key]

    def _credit(self, now: float, day_key: str, app: str, title: str, dt: float) -> None:
        day = self._day(day_key)
        apps = day["apps"]
        if app not in apps and len(apps) >= APPS_PER_DAY:
            app = OTHER_APP
        a = apps.setdefault(app, {"sec": 0.0, "titles": {}})
        a["sec"] = round(a["sec"] + dt, 1)
        titles = a["titles"]
        if title:
            if title not in titles and len(titles) >= TITLES_PER_APP:
                del titles[min(titles, key=titles.get)]
            titles[title] = round(titles.get(title, 0.0) + dt, 1)
        day["active_sec"] = round(day["active_sec"] + dt, 1)
        hour = str(local(now).hour)
        h = day["hours"].setdefault(hour, {})
        h[app] = round(h.get(app, 0.0) + dt, 1)
        night_date = None
        t = local(now)
        if NIGHT_START <= t.hour < NIGHT_END:
            night_date = t.date().isoformat()
            n = self.state["night"]
            if n.get("date") != night_date:
                n["date"], n["sec"] = night_date, 0.0
            n["sec"] = round(n["sec"] + dt, 1)
        self._recent.append((now, day_key, hour, app, title, dt, night_date))

    def _uncredit(self, rec: tuple) -> None:
        _ts, day_key, hour, app, title, dt, night_date = rec
        day = self.state["days"].get(day_key)
        if not day:
            return
        a = day["apps"].get(app)
        if a:
            a["sec"] = round(max(0.0, a["sec"] - dt), 1)
            if title in a["titles"]:
                a["titles"][title] = round(max(0.0, a["titles"][title] - dt), 1)
        day["active_sec"] = round(max(0.0, day["active_sec"] - dt), 1)
        h = day["hours"].get(hour)
        if h and app in h:
            h[app] = round(max(0.0, h[app] - dt), 1)
        n = self.state["night"]
        if night_date and n.get("date") == night_date:
            n["sec"] = round(max(0.0, n["sec"] - dt), 1)

    def _add_break(self, start: float, end: float) -> None:
        self.state["last_break"] = [start, end]
        day = self._day(logical_day(end))
        day["breaks"].append([round(start), round(end)])
        del day["breaks"][:-BREAKS_PER_DAY]

    # --- события ---
    def working_now(self, now: float) -> bool:
        lw = self.state["session"].get("last_work")
        return lw is not None and not self.idle and now - lw <= 2 * INTERVAL + 10

    def session_length(self, now: float) -> float:
        s = self.state["session"]
        if s.get("start") is None or s.get("last_work") is None or now - s["last_work"] >= BREAK_SEC:
            return 0.0
        return s["last_work"] - s["start"]

    def due_events(self, now: float) -> list[Event]:
        st = self.state
        out = []
        alerts = st["alerts"]
        if self.working_now(now):
            length = self.session_length(now)
            last = alerts.get("long")
            if length >= LONG_SESSION and (last is None or not 0 <= now - last < LONG_REPEAT):
                out.append(Event("long_session",
                                 f"Хозяин работает без перерыва {fmt_dur(length)} "
                                 f"(с {hhmm(st['session']['start'])}).", "normal"))
        t = local(now)
        if NIGHT_START <= t.hour < NIGHT_END:
            key = t.date().isoformat()
            n = st["night"]
            la = st.get("last_active")
            if (n.get("date") == key and n.get("sec", 0) >= NIGHT_MIN_SEC
                    and alerts.get("night") != key and not self.idle
                    and la is not None and now - la <= 2 * INTERVAL + 10):
                out.append(Event("night", f"Хозяин за компьютером глубокой ночью, в {hhmm(now)}.",
                                 "normal"))
        return out

    def mark_sent(self, kind: str, now: float) -> None:
        if kind == "long_session":
            self.state["alerts"]["long"] = now
        elif kind == "night":
            self.state["alerts"]["night"] = local(now).date().isoformat()


# ---------------------------------------------------------------- сводка

def _resolve_day(state: dict, now: float, day: str | None) -> str | None:
    d = (day or "").strip().lower()
    today = logical_day(now)
    if d in ("", "сегодня", "today"):
        return today
    if d in ("вчера", "yesterday"):
        return (datetime.fromisoformat(today) - timedelta(days=1)).date().isoformat()
    try:
        return datetime.fromisoformat(d).date().isoformat()
    except ValueError:
        return None


def _top_apps(day: dict, n: int) -> list[tuple[str, float]]:
    apps = [(k, v.get("sec", 0.0)) for k, v in day.get("apps", {}).items()]
    apps = [a for a in apps if a[1] >= 30]
    return sorted(apps, key=lambda a: -a[1])[:n]


def summary(state: dict, now: float, day: str | None = None, details: bool = False) -> str:
    """Короткая сводка для Хизер: топ приложений, сессия, перерывы, что сейчас."""
    key = _resolve_day(state, now, day)
    if key is None:
        return "Не понимаю день: нужно «сегодня», «вчера» или дата ГГГГ-ММ-ДД."
    today = key == logical_day(now)
    d = state["days"].get(key)
    lines = []
    label = "Сегодня" if today else key
    if not d or d.get("active_sec", 0) < 30:
        lines.append(f"{label}: активности за компьютером почти не было"
                     + ("." if today else " (или данных нет — храню 14 дней)."))
    else:
        span = ""
        if d.get("first") and d.get("last"):
            span = f", с {hhmm(d['first'])} до {hhmm(d['last'])}"
        lines.append(f"{label}: активно за компьютером {fmt_dur(d['active_sec'])}{span} "
                     f"(день считаю с {DAY_START_HOUR:02d}:00).")
        top = _top_apps(d, 6)
        if top:
            lines.append("Больше всего: " + "; ".join(f"{a} — {fmt_dur(s)}" for a, s in top) + ".")
        if details:
            for a, _s in top:
                titles = d["apps"][a].get("titles", {})
                best = sorted(titles.items(), key=lambda t: -t[1])[:4]
                best = [(t, s) for t, s in best if s >= 60]
                if best:
                    lines.append(f"  {a}: " + "; ".join(f"«{t}» {fmt_dur(s)}" for t, s in best))
        breaks = d.get("breaks", [])
        lines.append(f"Перерывов от 5 минут: {len(breaks)}; переключений окон: {d.get('switches', 0)}.")

    if today:
        st = state
        updated = st.get("updated")
        if updated is None or now - updated > 5 * 60:
            lines.append("Датчик давно не обновлял данные — сводка может быть неполной.")
        s = st.get("session") or {}
        lw = s.get("last_work")
        cur = st.get("current") or {}
        if lw is not None and now - lw < BREAK_SEC and s.get("start") is not None:
            lines.append(f"Без перерыва: {fmt_dur(lw - s['start'])} (с {hhmm(s['start'])}).")
            lb = st.get("last_break")
            if lb:
                lines.append(f"Последний перерыв: {hhmm(lb[0])}–{hhmm(lb[1])} "
                             f"({fmt_dur(lb[1] - lb[0])}).")
            else:
                lines.append("Перерывов, о которых я знаю, не было.")
        else:
            la = st.get("last_active")
            if la is not None and now - la <= 2 * INTERVAL + 10:
                since = f" (с {hhmm(lw)})" if lw is not None else ""
                lines.append(f"Сейчас перерыв в работе{since}, но он за компьютером "
                             f"(например, смотрит видео).")
            elif la is not None:
                lines.append(f"Сейчас перерыв или его нет за компьютером: последняя активность "
                             f"в {hhmm(la)} ({fmt_dur(now - la)} назад).")
        if cur.get("app") and cur.get("seen") and now - cur["seen"] <= 2 * INTERVAL + 10:
            where = f", монитор {cur['monitor']}" if cur.get("monitor") else ""
            title = f" «{cur['title']}»" if cur.get("title") else ""
            lines.append(f"Сейчас: {cur['app']}{title}{where}; в этом окне "
                         f"{fmt_dur(now - cur.get('since', now))}.")
        if d:
            hour_key = str(local(now).hour)
            h = d.get("hours", {}).get(hour_key, {})
            hs = sorted(((a, v) for a, v in h.items() if v >= 30), key=lambda x: -x[1])[:3]
            if hs:
                lines.append(f"В этот час ({hour_key}:00–): "
                             + "; ".join(f"{a} {fmt_dur(v)}" for a, v in hs) + ".")
    return "\n".join(lines)


def recent_days(state: dict, now: float, n: int = 7) -> str:
    n = max(1, min(KEEP_DAYS, int(n)))
    today = datetime.fromisoformat(logical_day(now))
    lines = []
    for i in range(n):
        key = (today - timedelta(days=i)).date().isoformat()
        d = state["days"].get(key)
        if not d or d.get("active_sec", 0) < 30:
            lines.append(f"{key}: нет данных или не работал.")
            continue
        top = ", ".join(f"{a} {fmt_dur(s)}" for a, s in _top_apps(d, 3))
        span = f"{hhmm(d['first'])}–{hhmm(d['last'])}" if d.get("first") and d.get("last") else ""
        lines.append(f"{key}: {fmt_dur(d['active_sec'])} {span}; перерывов {len(d.get('breaks', []))}"
                     + (f"; {top}" if top else "") + ".")
    return "\n".join(lines)
