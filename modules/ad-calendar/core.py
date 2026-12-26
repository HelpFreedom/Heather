"""Ядро модуля ad-calendar: календарь рекламы хозяина (QtNotes) и учёт.

Чтение календаря — прямое чтение одного файла <vault>/calendar/events.json.
Запись — только через код QtNotes (qtn_helper.py в venv приложения), чтобы правка ушла
в журнал синхронизации и дошла до телефона. Учёт (время, формат, цена, оплата) —
state/ledger.json модуля. Заметки QtNotes (folders/, blobs/, index.sqlite, sync.sqlite)
модуль не открывает никогда: единственные пути, которые он строит в хранилище, —
calendar/events.json; плюс settings.json приложения, чтобы узнать, где хранилище.
"""

from __future__ import annotations

import calendar as _calendar
import datetime as dt
import fcntl
import json
import os
import re
import subprocess
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

MODULE_DIR = Path(__file__).resolve().parent
HELPER = MODULE_DIR / "qtn_helper.py"
# Что запускается — константы кода, а не правимый config.json: правка конфига не может
# подменить программу, которую модуль запускает.
QTNOTES_APP_DIR = Path(os.environ.get("QTNOTES_APP_DIR") or Path.home() / ".local/share/qtnotes/app")
QTNOTES_PYTHON = QTNOTES_APP_DIR / ".venv" / "bin" / "python"

ENC_MAGIC = b"QTNC1\n"           # так QtNotes помечает зашифрованные файлы
MAX_EVENTS_BYTES = 5 * 1024 * 1024
ACTIVE = ("active", "moved")
STATUS_RU = {"active": "в календаре", "moved": "перенесена", "cancelled": "отменена мной",
             "removed_by_owner": "удалена хозяином"}
HISTORY_CAP = 30
LOG_CAP = 256 * 1024
WRITE_TRIES = 3

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
TIME_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
COLOR_RE = re.compile(r"^#[0-9a-f]{6}$")
FMT_RE = re.compile(r"^\s*(\d{1,3})\s*/\s*(\d{1,4})\s*$")
SECRET_ENV_RE = re.compile(r"KEY|TOKEN|SECRET|PASSW|CREDENTIAL|COOKIE|AUTH", re.I)

DEFAULT_CHANNELS = [
    {"key": "channel_a", "title": "Канал А", "url": "", "color": "#3178bd", "aliases": ["канал а"]},
    {"key": "channel_b", "title": "Канал Б", "url": "", "color": "#308762", "aliases": ["канал б"]},
]

DEFAULT_CONFIG = {
    "version": 1,
    "timezone": "Europe/Moscow",
    "marker": "🖤",
    "exchange_word": "биржа",
    "channels": DEFAULT_CHANNELS,
    "other_channel_title": "другой канал",
}

ENTRY_DEFAULTS = {
    "channel": None, "advertiser": None, "date": None, "name": None, "color": None,
    "time": None, "fmt": None, "top_hours": None, "hold_hours": None,
    "price_rub": None, "paid": False, "paid_at": None, "paid_amount_rub": None,
    "exchange": None, "mine": False, "note": None, "status": "active",
    "history": [], "created_at": None, "updated_at": None,
    "written_name": None,   # последнее название, которое записала я (для моих меток)
}


class CalendarError(Exception):
    """Понятный отказ для Хизер (текст уходит ей как есть)."""


# ---------- мелочи ----------

def _atomic_write(path: Path, text: str, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _clean_text(value, field: str, limit: int = 80, required: bool = False):
    if value is None:
        if required:
            raise CalendarError(f"нужно поле {field}")
        return None
    if not isinstance(value, str):
        raise CalendarError(f"{field}: нужна строка")
    s = " ".join(value.split())
    if any(ord(c) < 32 for c in s):
        raise CalendarError(f"{field}: управляющие символы")
    if required and not s:
        raise CalendarError(f"нужно поле {field}")
    if len(s) > limit:
        raise CalendarError(f"{field}: длиннее {limit} символов")
    return s or None


def parse_date(value, field: str = "date") -> str:
    if not isinstance(value, str) or not DATE_RE.match(value.strip()):
        raise CalendarError(f"{field}: дата нужна в виде ГГГГ-ММ-ДД")
    try:
        return dt.date.fromisoformat(value.strip()).isoformat()
    except ValueError:
        raise CalendarError(f"{field}: такой даты нет") from None


def parse_time(value):
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise CalendarError("time: нужно ЧЧ:ММ по Москве")
    m = TIME_RE.match(value.strip())
    if not m:
        raise CalendarError("time: нужно ЧЧ:ММ по Москве, например 12:00")
    return f"{int(m.group(1)):02d}:{m.group(2)}"


def parse_fmt(value) -> dict:
    """«H/D» → часы в топе и часы в ленте до удаления. Нераспознанное — как строка."""
    if value is None:
        return {"fmt": None, "top_hours": None, "hold_hours": None}
    if not isinstance(value, (str, int)):
        raise CalendarError("fmt: нужна строка вроде 1/24")
    s = _clean_text(str(value), "fmt", limit=40)
    if s is None:
        return {"fmt": None, "top_hours": None, "hold_hours": None}
    m = FMT_RE.match(s)
    if m and int(m.group(2)) > 0 and int(m.group(1)) <= int(m.group(2)):
        h, d = int(m.group(1)), int(m.group(2))
        return {"fmt": f"{h}/{d}", "top_hours": h, "hold_hours": d}
    return {"fmt": s, "top_hours": None, "hold_hours": None}


def parse_price(value, field: str = "price_rub"):
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise CalendarError(f"{field}: нужно число рублей")
    try:
        v = float(str(value).replace(" ", "").replace(",", "."))
    except ValueError:
        raise CalendarError(f"{field}: нужно число рублей") from None
    if not (0 <= v <= 10_000_000) or v != v:
        raise CalendarError(f"{field}: от 0 до 10 000 000")
    return int(v) if v == int(v) else round(v, 2)


def parse_bool(value, field: str):
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().lower() in ("true", "да", "1", "yes"):
        return True
    if isinstance(value, str) and value.strip().lower() in ("false", "нет", "0", "no"):
        return False
    raise CalendarError(f"{field}: нужно true или false")


def _norm_color(c) -> str:
    return c.strip().lower() if isinstance(c, str) else ""


# ---------- конфиг ----------

def load_config(state_dir: Path) -> dict:
    """state/config.json; при первом запуске создаётся, новые поля дописываются миграцией."""
    path = state_dir / "config.json"
    cfg = None
    if path.exists():
        try:
            cfg = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cfg = None
        if not isinstance(cfg, dict):
            try:
                os.replace(path, path.with_name(f"config.broken-{int(time.time())}.json"))
            except OSError:
                pass
            cfg = None
    changed = cfg is None
    cfg = dict(cfg or {})
    for k, v in DEFAULT_CONFIG.items():
        if k not in cfg:
            cfg[k] = json.loads(json.dumps(v))
            changed = True
    chans = []
    for ch in cfg.get("channels") if isinstance(cfg.get("channels"), list) else []:
        if isinstance(ch, dict) and isinstance(ch.get("key"), str) and \
                COLOR_RE.match(_norm_color(ch.get("color"))):
            chans.append({"key": ch["key"], "title": str(ch.get("title") or ch["key"]),
                          "url": str(ch.get("url") or ""), "color": _norm_color(ch["color"]),
                          "aliases": [str(a).lower() for a in ch.get("aliases") or []]})
    if not chans:
        chans = json.loads(json.dumps(DEFAULT_CHANNELS))
        cfg["channels"] = chans
        changed = True
    if not isinstance(cfg.get("marker"), str) or not cfg["marker"].strip():
        cfg["marker"] = DEFAULT_CONFIG["marker"]
        changed = True
    if changed:
        _atomic_write(path, json.dumps(cfg, ensure_ascii=False, indent=2) + "\n")
    out = dict(cfg)
    out["channels"] = chans
    return out


def resolve_vault(cfg: dict, env=None) -> Path:
    """Папка хранилища QtNotes — тем же правилом, что у приложения:
    QTNOTES_VAULT > settings.json["vault_path"] > $XDG_DATA_HOME/QtNotes."""
    env = os.environ if env is None else env
    if env.get("QTNOTES_VAULT"):
        return Path(env["QTNOTES_VAULT"])
    conf_home = Path(env.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    try:
        settings = json.loads((conf_home / "QtNotes" / "settings.json").read_text("utf-8"))
        if isinstance(settings, dict) and settings.get("vault_path"):
            return Path(settings["vault_path"])
    except (OSError, ValueError):
        pass
    data_home = Path(env.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    return data_home / "QtNotes"


def events_path(vault: Path) -> Path:
    return vault / "calendar" / "events.json"


def read_events(vault: Path) -> list[dict]:
    """События календаря прямым чтением events.json (только этот файл)."""
    path = events_path(vault)
    last = None
    for _ in range(3):
        try:
            if path.stat().st_size > MAX_EVENTS_BYTES:
                raise CalendarError("events.json подозрительно большой — не читаю")
            raw = path.read_bytes()
        except FileNotFoundError:
            return []
        except OSError as e:
            raise CalendarError(f"не могу прочитать календарь: {e.strerror}") from None
        if raw.startswith(ENC_MAGIC):
            raise CalendarError("календарь QtNotes зашифрован ПИНом — не могу его читать")
        try:
            data = json.loads(raw.decode("utf-8"))
            break
        except (ValueError, UnicodeDecodeError) as e:
            last = e
            time.sleep(0.2)
    else:
        raise CalendarError(f"events.json не читается как JSON ({type(last).__name__})")
    if not isinstance(data, list):
        raise CalendarError("events.json: ожидала список событий")
    out = []
    for d in data:
        if not isinstance(d, dict) or not isinstance(d.get("id"), str):
            continue
        date = d.get("date")
        if not isinstance(date, str) or not DATE_RE.match(date):
            continue
        out.append({"id": d["id"], "date": date, "name": str(d.get("name") or ""),
                    "color": _norm_color(d.get("color"))})
    return out


# ---------- запись через QtNotes ----------

def clean_env(env=None) -> dict:
    env = dict(os.environ if env is None else env)
    return {k: v for k, v in env.items() if not SECRET_ENV_RE.search(k)
            and not k.startswith("PYTHON")}


class QtNotesWriter:
    """Пишет в календарь коротким процессом python из venv QtNotes (без shell, 20 с)."""

    def __init__(self, python: str, app_dir: str, vault: Path, timeout: float = 20.0,
                 extra_env: dict | None = None):
        self.python = os.path.expanduser(python)
        self.app_dir = os.path.expanduser(app_dir)
        self.vault = Path(vault)
        self.timeout = timeout
        self.extra_env = extra_env or {}

    def _call(self, req: dict) -> dict:
        if not (os.path.isfile(self.python) and os.access(self.python, os.X_OK)):
            raise CalendarError("не могу писать в календарь: нет python из venv QtNotes")
        if not os.path.isfile(os.path.join(self.app_dir, "qtnotes", "storage", "vault.py")):
            raise CalendarError("не могу писать в календарь: не нашла код QtNotes")
        req = dict(req, app_dir=self.app_dir, vault=str(self.vault))
        env = clean_env()
        env.update(self.extra_env)
        env["QTNOTES_VAULT"] = str(self.vault)
        try:
            proc = subprocess.run(
                [self.python, "-B", "-E", "-s", str(HELPER)],
                input=json.dumps(req, ensure_ascii=False), capture_output=True, text=True,
                timeout=self.timeout, env=env, cwd=str(MODULE_DIR), shell=False)
        except subprocess.TimeoutExpired:
            raise CalendarError("не могу писать в календарь: QtNotes не ответил за 20 с") from None
        except OSError as e:
            raise CalendarError(f"не могу писать в календарь: {e.strerror}") from None
        lines = [ln for ln in (proc.stdout or "").splitlines() if ln.strip()]
        try:
            resp = json.loads(lines[-1]) if lines else None
        except ValueError:
            resp = None
        if not isinstance(resp, dict):
            raise CalendarError(f"не могу писать в календарь: помощник упал (код {proc.returncode})")
        if not resp.get("ok"):
            raise CalendarError("не могу писать в календарь: " + str(resp.get("error")))
        return resp

    def add(self, date: str, name: str, color: str) -> dict:
        return self._call({"op": "add", "date": date, "name": name, "color": color})

    def update(self, event_id: str, name=None, color=None, date=None) -> dict:
        return self._call({"op": "update", "id": event_id, "name": name, "color": color,
                           "date": date})

    def delete(self, event_id: str) -> dict:
        return self._call({"op": "delete", "id": event_id})

    def restore(self, event: dict) -> dict:
        return self._call({"op": "restore", "id": event["id"], "date": event["date"],
                           "name": event["name"], "color": event["color"]})


# ---------- модуль ----------

class AdCalendar:
    def __init__(self, state_dir, writer=None, env=None, now_fn=None, retry_delay=0.5):
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.state_dir, 0o700)
        except OSError:
            pass
        self.env = env
        self.cfg = load_config(self.state_dir)
        self.vault = resolve_vault(self.cfg, env)
        self.writer = writer or QtNotesWriter(str(QTNOTES_PYTHON), str(QTNOTES_APP_DIR),
                                              self.vault)
        self.now_fn = now_fn
        self.retry_delay = retry_delay
        self.ledger_path = self.state_dir / "ledger.json"
        self.log_path = self.state_dir / "log.txt"

    # --- время ---
    def _tz(self):
        try:
            from zoneinfo import ZoneInfo
            return ZoneInfo(self.cfg.get("timezone") or "Europe/Moscow")
        except Exception:  # noqa: BLE001 — нет tzdata: Москва без перехода на летнее
            return dt.timezone(dt.timedelta(hours=3))

    def now(self) -> dt.datetime:
        return self.now_fn() if self.now_fn else dt.datetime.now(self._tz())

    def today(self) -> dt.date:
        return self.now().date()

    # --- журнал (только id и тип, без имён и денег) ---
    def _log(self, kind: str, event_id: str = "-", result: str = "ok") -> None:
        safe = re.sub(r"[^A-Za-z0-9_-]", "", str(event_id))[:64] or "-"
        line = f"{self.now().isoformat(timespec='seconds')} {kind} {safe} {result}\n"
        try:
            if self.log_path.exists() and self.log_path.stat().st_size > LOG_CAP:
                tail = self.log_path.read_text("utf-8", errors="replace")[-LOG_CAP // 2:]
                _atomic_write(self.log_path, tail[tail.find("\n") + 1:])
            fd = os.open(self.log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as f:
                f.write(line)
        except OSError:
            pass

    # --- учёт ---
    def _load_ledger(self) -> dict:
        if not self.ledger_path.exists():
            return {"version": 1, "entries": {}}
        try:
            data = json.loads(self.ledger_path.read_text("utf-8"))
        except (OSError, ValueError):
            raise CalendarError("state/ledger.json повреждён — не трогаю его, нужна помощь "
                                "хозяина") from None
        if not isinstance(data, dict) or not isinstance(data.get("entries"), dict):
            raise CalendarError("state/ledger.json незнакомого вида — не трогаю его")
        for eid, e in list(data["entries"].items()):
            if not isinstance(e, dict):
                del data["entries"][eid]
                continue
            for k, v in ENTRY_DEFAULTS.items():
                e.setdefault(k, json.loads(json.dumps(v)))
            if e["status"] not in STATUS_RU:
                e["status"] = "active"
        data["version"] = 1
        return data

    def _save_ledger(self, ledger: dict) -> None:
        _atomic_write(self.ledger_path, json.dumps(ledger, ensure_ascii=False, indent=1) + "\n")

    @contextmanager
    def _session(self):
        """Замок на state/, свежий календарь, учёт и сверка — перед каждым инструментом."""
        lock = os.open(self.state_dir / ".lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
            ctx = {"events": read_events(self.vault), "ledger": self._load_ledger(),
                   "dirty": False}
            ctx["changes"] = self._reconcile(ctx)
            yield ctx
            if ctx["dirty"] or ctx["changes"]:
                self._save_ledger(ctx["ledger"])
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
            os.close(lock)

    def _hist(self, entry: dict, what: str, **extra) -> None:
        h = {"at": self.now().isoformat(timespec="seconds"), "what": what}
        h.update({k: v for k, v in extra.items() if v is not None})
        entry["history"] = (entry.get("history") or [])[-(HISTORY_CAP - 1):] + [h]
        entry["updated_at"] = h["at"]

    # --- каналы ---
    def channel_of_color(self, color: str) -> str:
        c = _norm_color(color)
        for ch in self.cfg["channels"]:
            if ch["color"] == c:
                return ch["key"]
        return "other"

    def channel_title(self, key: str) -> str:
        for ch in self.cfg["channels"]:
            if ch["key"] == key:
                return ch["title"]
        return self.cfg.get("other_channel_title") or "другой канал"

    def resolve_channel(self, value, allow_other: bool = False) -> str:
        if not isinstance(value, str) or not value.strip():
            raise CalendarError("нужен канал: " + self._channel_hint())
        v = " ".join(value.strip().lower().split())
        for ch in self.cfg["channels"]:
            if v in (ch["key"].lower(), ch["color"], ch["title"].lower()) or v in ch["aliases"]:
                return ch["key"]
        if v in ("other", "другой", "другой канал"):
            if allow_other:
                return "other"
            raise CalendarError("other — фильтр только для просмотра. Уточни у хозяина конкретный канал. "
                                + self._channel_hint())
        raise CalendarError(f"не знаю канал «{value}». Есть: " + self._channel_hint())

    def _channel_hint(self) -> str:
        return ", ".join(f"{c['key']} ({c['title']}, {c['color']})" for c in self.cfg["channels"])

    def _color_of(self, key: str) -> str:
        for ch in self.cfg["channels"]:
            if ch["key"] == key:
                return ch["color"]
        raise CalendarError("у канала нет цвета")

    def is_exchange_name(self, name: str) -> bool:
        word = (self.cfg.get("exchange_word") or "биржа").lower()
        return word in (name or "").lower()

    # --- сверка ---
    def _reconcile(self, ctx: dict) -> list[dict]:
        by_id = {e["id"]: e for e in ctx["events"]}
        changes = []
        for eid, entry in ctx["ledger"]["entries"].items():
            ev = by_id.get(eid)
            who = "моя" if entry["mine"] else "его"
            label = entry.get("advertiser") or entry.get("name")
            if ev is None:
                if entry["status"] in ACTIVE:
                    entry["status"] = "removed_by_owner"
                    self._hist(entry, "removed_by_owner")
                    changes.append({"id": eid, "метка": who, "рекламодатель": label,
                                    "что": "удалена из календаря (хозяином или с телефона), "
                                           "не восстанавливаю"})
                continue
            if entry["status"] not in ACTIVE:
                entry["status"] = "active"
                self._hist(entry, "reappeared")
                changes.append({"id": eid, "метка": who, "рекламодатель": label,
                                "что": "снова появилась в календаре"})
            if entry.get("date") and ev["date"] != entry["date"]:
                self._hist(entry, "moved", **{"from": entry["date"], "to": ev["date"]})
                changes.append({"id": eid, "метка": who, "рекламодатель": label,
                                "что": f"перенесена с {entry['date']} на {ev['date']}"})
                entry["status"] = "moved"
            entry["date"] = ev["date"]
            if entry.get("name") is not None and ev["name"] != entry["name"]:
                self._hist(entry, "renamed", **{"from": entry["name"], "to": ev["name"]})
                changes.append({"id": eid, "метка": who, "рекламодатель": label,
                                "что": f"переименована: «{entry['name']}» → «{ev['name']}»"})
            entry["name"] = ev["name"]
            if entry.get("color") and ev["color"] != entry["color"]:
                new_ch = self.channel_of_color(ev["color"])
                self._hist(entry, "recolored", **{"from": entry.get("channel"), "to": new_ch})
                changes.append({"id": eid, "метка": who, "рекламодатель": label,
                                "что": f"сменила канал: {self.channel_title(new_ch)}"})
            entry["color"] = ev["color"]
            entry["channel"] = self.channel_of_color(ev["color"])
        return changes

    # --- представление ---
    def _exchange(self, ev: dict, entry: dict | None) -> bool:
        if entry and entry.get("exchange") is not None:
            return bool(entry["exchange"])
        return self.is_exchange_name(ev["name"] if ev else (entry or {}).get("name", ""))

    def _view(self, ev: dict, entry: dict | None) -> dict:
        ch = self.channel_of_color(ev["color"])
        mine = bool(entry and entry.get("mine"))
        v = {"id": ev["id"], "date": ev["date"], "name": ev["name"], "channel": ch,
             "channel_title": self.channel_title(ch), "метка": "моя" if mine else "его",
             "exchange": self._exchange(ev, entry)}
        if entry:
            for k in ("advertiser", "time", "fmt", "top_hours", "hold_hours", "price_rub",
                      "paid", "paid_at", "paid_amount_rub", "note"):
                if entry.get(k) not in (None, ""):
                    v[k] = entry[k]
            v["paid"] = bool(entry.get("paid"))
            if entry.get("status") == "moved":
                v["status"] = "перенесена"
        else:
            v["учёт"] = "нет данных"
        return v

    def _range(self, frm, to, default_days: int, max_days: int):
        start = parse_date(frm, "from") if frm else self.today().isoformat()
        end = parse_date(to, "to") if to else \
            (dt.date.fromisoformat(start) + dt.timedelta(days=default_days)).isoformat()
        if end < start:
            raise CalendarError("to раньше from")
        if (dt.date.fromisoformat(end) - dt.date.fromisoformat(start)).days > max_days:
            raise CalendarError(f"слишком большой промежуток: не больше {max_days} дней")
        return start, end

    def _busy(self, events, channel: str, date: str, exclude_id: str | None = None):
        return [e for e in events if e["date"] == date and e["id"] != exclude_id
                and self.channel_of_color(e["color"]) == channel]

    def _conflict_text(self, ctx, busy: list[dict], channel: str, date: str) -> str:
        entries = ctx["ledger"]["entries"]
        who = []
        for e in busy:
            en = entries.get(e["id"])
            who.append(f"«{e['name']}» ({'моя' if en and en.get('mine') else 'его'} метка, "
                       f"id {e['id']})")
        return (f"{date} в канале {self.channel_title(channel)} уже стоит реклама: "
                + ", ".join(who) + ". Две рекламы в одном канале в один день не ставлю.")

    def _label(self, advertiser: str, fmt: str | None) -> str:
        parts = [advertiser] + ([fmt] if fmt else []) + [self.cfg["marker"].strip()]
        return " ".join(parts)

    # --- запись с проверкой ---
    def _verify(self, want_id: str, check) -> tuple[bool, list[dict]]:
        events = read_events(self.vault)
        ev = next((e for e in events if e["id"] == want_id), None)
        return check(ev), events

    def _write_add(self, date, name, color) -> dict:
        resp = self.writer.add(date, name, color)
        ev = resp.get("event") or {}
        if not isinstance(ev.get("id"), str):
            raise CalendarError("QtNotes не вернул id события")
        ev = {"id": ev["id"], "date": date, "name": name, "color": color}
        for attempt in range(WRITE_TRIES):
            ok, _ = self._verify(ev["id"], lambda e: e is not None)
            if ok:
                return {"event": ev, "warning": resp.get("warning")}
            if attempt < WRITE_TRIES - 1:
                time.sleep(self.retry_delay)
                self.writer.restore(ev)
        self._log("add", ev["id"], "not_visible")
        raise CalendarError("QtNotes записал событие, но в календаре его не видно — проверь "
                            "приложение")

    def _write_update(self, eid, name=None, color=None, date=None) -> dict:
        def matches(e):
            if e is None:
                raise CalendarError("метка пропала из календаря во время правки")
            return ((name is None or e["name"] == name) and
                    (color is None or e["color"] == color) and
                    (date is None or e["date"] == date))
        resp = {}
        for attempt in range(WRITE_TRIES):
            resp = self.writer.update(eid, name=name, color=color, date=date)
            ok, _ = self._verify(eid, matches)
            if ok:
                return resp
            time.sleep(self.retry_delay)
        self._log("update", eid, "not_visible")
        raise CalendarError("QtNotes принял правку, но в календаре её не видно")

    def _write_delete(self, eid) -> dict:
        resp = {}
        for attempt in range(WRITE_TRIES):
            resp = self.writer.delete(eid)
            ok, events = self._verify(eid, lambda e: e is None)
            if ok:
                return resp
            time.sleep(self.retry_delay)
        self._log("delete", eid, "not_visible")
        raise CalendarError("QtNotes принял удаление, но метка всё ещё в календаре")

    # ========== инструменты ==========

    def calendar_list(self, frm=None, to=None, channel=None) -> dict:
        start, end = self._range(frm, to, 30, 400)
        ch = self.resolve_channel(channel, allow_other=True) if channel else None
        with self._session() as ctx:
            entries = ctx["ledger"]["entries"]
            items = [self._view(e, entries.get(e["id"])) for e in ctx["events"]
                     if start <= e["date"] <= end and
                     (ch is None or self.channel_of_color(e["color"]) == ch)]
            items.sort(key=lambda v: (v["date"], v["channel"], v.get("time") or ""))
            out = {"from": start, "to": end, "count": len(items), "events": items}
            if ctx["changes"]:
                out["сверка"] = ctx["changes"]
            return out

    def calendar_free(self, channel, frm, to) -> dict:
        if not frm or not to:
            raise CalendarError("нужны from и to (ГГГГ-ММ-ДД)")
        start, end = self._range(frm, to, 0, 92)
        ch = self.resolve_channel(channel)
        with self._session() as ctx:
            free, busy = [], {}
            d = dt.date.fromisoformat(start)
            while d.isoformat() <= end:
                b = self._busy(ctx["events"], ch, d.isoformat())
                if b:
                    busy[d.isoformat()] = [f"{e['name']} (id {e['id']})" for e in b]
                else:
                    free.append(d.isoformat())
                d += dt.timedelta(days=1)
            out = {"channel": ch, "channel_title": self.channel_title(ch), "from": start,
                   "to": end, "free": free, "busy": busy}
            if ctx["changes"]:
                out["сверка"] = ctx["changes"]
            return out

    def ad_add(self, channel, date, advertiser, time=None, fmt=None, price_rub=None,
               paid=None, exchange=None, note=None) -> dict:
        ch = self.resolve_channel(channel)
        date = parse_date(date)
        adv = _clean_text(advertiser, "advertiser", required=True)
        marker = self.cfg["marker"].strip()
        if marker in adv:
            raise CalendarError("в имени рекламодателя не должно быть маркера " + marker)
        t = parse_time(time)
        f = parse_fmt(fmt)
        price = parse_price(price_rub)
        paid_b = parse_bool(paid, "paid")
        exch = parse_bool(exchange, "exchange")
        note = _clean_text(note, "note", limit=300)
        if abs((dt.date.fromisoformat(date) - self.today()).days) > 366:
            raise CalendarError("дата дальше года от сегодня — проверь")
        name = self._label(adv, f["fmt"])
        if len(name) > 200:
            raise CalendarError("слишком длинное название")
        color = self._color_of(ch)
        with self._session() as ctx:
            busy = self._busy(ctx["events"], ch, date)
            if busy:
                self._log("add", "-", "conflict")
                raise CalendarError(self._conflict_text(ctx, busy, ch, date))
            res = self._write_add(date, name, color)
            ev = res["event"]
            now = self.now().isoformat(timespec="seconds")
            entry = json.loads(json.dumps(ENTRY_DEFAULTS))
            entry.update({"channel": ch, "advertiser": adv, "date": date, "name": name,
                          "color": color, "time": t, **f, "price_rub": price,
                          "paid": bool(paid_b), "paid_at": self.today().isoformat() if paid_b
                          else None, "exchange": exch if exch is not None else
                          (True if self.is_exchange_name(adv) else None),
                          "mine": True, "note": note, "status": "active",
                          "written_name": name,
                          "created_at": now, "updated_at": now})
            self._hist(entry, "created")
            ctx["ledger"]["entries"][ev["id"]] = entry
            ctx["dirty"] = True
            self._save_ledger(ctx["ledger"])
            self._log("add", ev["id"])
            out = {"ok": True, "сделано": f"поставила метку «{name}» на {date} "
                                          f"({self.channel_title(ch)})",
                   "event": self._view({**ev}, entry)}
            if res.get("warning"):
                out["warning"] = res["warning"]
            if ctx["changes"]:
                out["сверка"] = ctx["changes"]
            return out

    def _get_event(self, ctx, event_id) -> dict:
        if not isinstance(event_id, str) or not event_id.strip():
            raise CalendarError("нужен event_id")
        ev = next((e for e in ctx["events"] if e["id"] == event_id.strip()), None)
        if ev is None:
            entry = ctx["ledger"]["entries"].get(event_id.strip())
            if entry:
                raise CalendarError(f"метки {event_id} нет в календаре "
                                    f"({STATUS_RU.get(entry['status'], entry['status'])}); "
                                    "сама не восстанавливаю")
            raise CalendarError(f"в календаре нет события {event_id}")
        return ev

    def _entry_for(self, ctx, ev) -> dict:
        entries = ctx["ledger"]["entries"]
        if ev["id"] not in entries:
            now = self.now().isoformat(timespec="seconds")
            e = json.loads(json.dumps(ENTRY_DEFAULTS))
            e.update({"channel": self.channel_of_color(ev["color"]), "date": ev["date"],
                      "name": ev["name"], "color": ev["color"], "mine": False,
                      "created_at": now, "updated_at": now})
            entries[ev["id"]] = e
        return entries[ev["id"]]

    def _apply_fields(self, entry, *, time=None, fmt=None, price_rub=None, paid=None,
                      exchange=None, advertiser=None, note=None) -> list[str]:
        """Поля учёта; возвращает список изменённых (имена полей, без значений)."""
        changed = []
        if time is not None:
            entry["time"] = parse_time(time)
            changed.append("time")
        if fmt is not None:
            entry.update(parse_fmt(fmt))
            changed.append("fmt")
        if price_rub is not None:
            entry["price_rub"] = parse_price(price_rub)
            changed.append("price_rub")
        if paid is not None:
            p = parse_bool(paid, "paid")
            entry["paid"] = p
            entry["paid_at"] = (entry.get("paid_at") or self.today().isoformat()) if p else None
            if not p:
                entry["paid_amount_rub"] = None
            changed.append("paid")
        if exchange is not None:
            entry["exchange"] = parse_bool(exchange, "exchange")
            changed.append("exchange")
        if advertiser is not None:
            entry["advertiser"] = _clean_text(advertiser, "advertiser", required=True)
            changed.append("advertiser")
        if note is not None:
            entry["note"] = _clean_text(note, "note", limit=300)
            changed.append("note")
        return changed

    def ad_note(self, event_id, time=None, fmt=None, price_rub=None, paid=None,
                exchange=None, advertiser=None, note=None) -> dict:
        with self._session() as ctx:
            ev = self._get_event(ctx, event_id)
            existed = ev["id"] in ctx["ledger"]["entries"]
            # сначала проверяем поля на копии, чтобы плохой ввод не оставил пустую запись
            probe = json.loads(json.dumps(ctx["ledger"]["entries"].get(ev["id"])
                                          or ENTRY_DEFAULTS))
            changed = self._apply_fields(probe, time=time, fmt=fmt, price_rub=price_rub,
                                         paid=paid, exchange=exchange,
                                         advertiser=advertiser, note=note)
            if not changed:
                raise CalendarError("нечего записать: укажи time, fmt, price_rub, paid, "
                                    "exchange, advertiser или note")
            entry = self._entry_for(ctx, ev)
            self._apply_fields(entry, time=time, fmt=fmt, price_rub=price_rub, paid=paid,
                               exchange=exchange, advertiser=advertiser, note=note)
            self._hist(entry, "noted" if existed else "noted_first", fields=changed)
            ctx["dirty"] = True
            self._log("note", ev["id"])
            out = {"ok": True, "сделано": "учёт записан, календарь не трогала",
                   "event": self._view(ev, entry)}
            if ctx["changes"]:
                out["сверка"] = ctx["changes"]
            return out

    def ad_update(self, event_id, date=None, advertiser=None, channel=None, time=None,
                  fmt=None, price_rub=None, paid=None, exchange=None, note=None) -> dict:
        with self._session() as ctx:
            ev = self._get_event(ctx, event_id)
            entry = ctx["ledger"]["entries"].get(ev["id"])
            if not entry or not entry.get("mine"):
                self._log("update", ev["id"], "refused_owner")
                raise CalendarError("это его метка: в календаре её не меняю, учёт пишу "
                                    "через ad_note")
            new_date = parse_date(date) if date is not None else None
            new_ch = self.resolve_channel(channel) if channel is not None else None
            probe = json.loads(json.dumps(entry))
            changed = self._apply_fields(probe, time=time, fmt=fmt, price_rub=price_rub,
                                         paid=paid, exchange=exchange,
                                         advertiser=advertiser, note=note)
            target_date = new_date or ev["date"]
            target_ch = new_ch or self.channel_of_color(ev["color"])
            cal = {}
            if new_date and new_date != ev["date"]:
                cal["date"] = new_date
            if new_ch and new_ch != self.channel_of_color(ev["color"]):
                cal["color"] = self._color_of(new_ch)
            notes = []
            if "advertiser" in changed or "fmt" in changed:
                # переименовываем, только если хозяин сам не переименовал мою метку
                written = entry.get("written_name")
                if written is None or written == ev["name"]:
                    new_name = self._label(probe["advertiser"] or ev["name"], probe["fmt"])
                    if new_name != ev["name"]:
                        cal["name"] = new_name
                else:
                    notes.append("хозяин переименовал эту метку — название в календаре "
                                 "не трогаю, поменяла только учёт")
            if not changed and not cal and not (new_date or new_ch):
                raise CalendarError("нечего менять")
            if "date" in cal or "color" in cal:
                busy = self._busy(ctx["events"], target_ch, target_date, exclude_id=ev["id"])
                if busy:
                    self._log("update", ev["id"], "conflict")
                    raise CalendarError(self._conflict_text(ctx, busy, target_ch, target_date))
            warning = None
            if cal:
                resp = self._write_update(ev["id"], **cal)
                warning = resp.get("warning")
                ev = dict(ev, **cal)
                entry["date"], entry["name"], entry["color"] = ev["date"], ev["name"], ev["color"]
                entry["channel"] = self.channel_of_color(ev["color"])
                entry["status"] = "active"
                if "name" in cal:
                    entry["written_name"] = ev["name"]
                self._hist(entry, "calendar_updated", fields=sorted(cal))
            self._apply_fields(entry, time=time, fmt=fmt, price_rub=price_rub, paid=paid,
                               exchange=exchange, advertiser=advertiser, note=note)
            if changed:
                self._hist(entry, "noted", fields=changed)
            ctx["dirty"] = True
            self._save_ledger(ctx["ledger"])
            self._log("update", ev["id"])
            out = {"ok": True, "сделано": ("метка в календаре обновлена" if cal
                                           else "учёт обновлён, календарь не менялся"),
                   "event": self._view(ev, entry)}
            if notes:
                out["заметка"] = notes
            if warning:
                out["warning"] = warning
            if ctx["changes"]:
                out["сверка"] = ctx["changes"]
            return out

    def ad_cancel(self, event_id, confirm=False) -> dict:
        if confirm is not True:
            raise CalendarError("удаление метки нужно подтвердить: confirm=true")
        with self._session() as ctx:
            ev = self._get_event(ctx, event_id)
            entry = ctx["ledger"]["entries"].get(ev["id"])
            if not entry or not entry.get("mine"):
                self._log("cancel", ev["id"], "refused_owner")
                raise CalendarError("это его метка: удалять её не буду")
            resp = self._write_delete(ev["id"])
            entry["status"] = "cancelled"
            self._hist(entry, "cancelled")
            ctx["dirty"] = True
            self._save_ledger(ctx["ledger"])
            self._log("cancel", ev["id"])
            out = {"ok": True, "сделано": f"метка «{ev['name']}» на {ev['date']} удалена"}
            if resp.get("warning"):
                out["warning"] = resp["warning"]
            if ctx["changes"]:
                out["сверка"] = ctx["changes"]
            return out

    def ad_paid(self, event_id, paid=True, amount_rub=None, date=None) -> dict:
        p = parse_bool(paid, "paid")
        p = True if p is None else p
        amount = parse_price(amount_rub, "amount_rub")
        when = parse_date(date) if date else self.today().isoformat()
        with self._session() as ctx:
            ev = self._get_event(ctx, event_id)
            entry = self._entry_for(ctx, ev)
            entry["paid"] = p
            entry["paid_at"] = when if p else None
            entry["paid_amount_rub"] = amount if p else None
            if p and amount is not None and entry.get("price_rub") is None:
                entry["price_rub"] = amount
            self._hist(entry, "paid" if p else "unpaid")
            ctx["dirty"] = True
            self._log("paid" if p else "unpaid", ev["id"])
            out = {"ok": True, "сделано": "оплата отмечена" if p else "оплата снята",
                   "event": self._view(ev, entry)}
            if self._exchange(ev, entry):
                out["заметка"] = "это биржа: она оплачивает сама, напоминать об оплате не нужно"
            if ctx["changes"]:
                out["сверка"] = ctx["changes"]
            return out

    def calendar_check(self) -> dict:
        with self._session() as ctx:
            entries = ctx["ledger"]["entries"]
            today = self.today().isoformat()
            horizon = (self.today() + dt.timedelta(days=60)).isoformat()
            no_data = []
            for ev in sorted(ctx["events"], key=lambda e: e["date"]):
                if not (today <= ev["date"] <= horizon):
                    continue
                en = entries.get(ev["id"])
                if en and en.get("mine"):
                    continue
                missing = [k for k in ("time", "fmt", "price_rub")
                           if not en or en.get(k) in (None, "")]
                if self._exchange(ev, en) and "price_rub" in missing:
                    missing.remove("price_rub")
                if missing:
                    no_data.append({"id": ev["id"], "date": ev["date"], "name": ev["name"],
                                    "channel": self.channel_of_color(ev["color"]),
                                    "нет": missing})
            mine_active = sum(1 for e in entries.values() if e["mine"] and e["status"] in ACTIVE)
            self._log("check", "-", f"changes={len(ctx['changes'])}")
            return {"ok": True, "изменения": ctx["changes"] or "без изменений",
                    "моих_меток_в_календаре": mine_active,
                    "его_события_без_данных": no_data[:50],
                    "без_данных_всего": len(no_data),
                    "окно": f"{today}…{horizon}"}

    # --- для датчика и ad_agenda (1.1) ---
    def snapshot(self) -> tuple[list[dict], dict]:
        """Календарь и учёт только чтением: без замка, без сверки, без записи.
        ledger.json пишется атомарной заменой, поэтому читается целиком или старым."""
        return read_events(self.vault), self._load_ledger()["entries"]

    def reconcile_quiet(self) -> int:
        """Сверка для датчика: обновляет учёт, в календарь не пишет, событий не шлёт.
        В журнал — только число изменений."""
        with self._session() as ctx:
            n = len(ctx["changes"])
        self._log("check", "sensor", f"changes={n}")
        return n

    def ledger_summary(self, frm=None, to=None, channel=None) -> dict:
        today = self.today()
        if not frm and not to:
            start = today.replace(day=1).isoformat()
            end = today.replace(day=_calendar.monthrange(today.year, today.month)[1]).isoformat()
        else:
            start, end = self._range(frm or today.replace(day=1).isoformat(), to, 30, 400)
        ch_filter = self.resolve_channel(channel, allow_other=True) if channel else None
        with self._session() as ctx:
            entries = ctx["ledger"]["entries"]
            by_ch, by_fmt = {}, {}
            no_price = 0
            for ev in ctx["events"]:
                ch = self.channel_of_color(ev["color"])
                if not (start <= ev["date"] <= end) or (ch_filter and ch != ch_filter):
                    continue
                en = entries.get(ev["id"])
                exch = self._exchange(ev, en)
                s = by_ch.setdefault(ch, {"title": self.channel_title(ch), "реклам": 0,
                                          "с_ценой": 0, "сумма_руб": 0, "оплачено_руб": 0,
                                          "не_оплачено_руб": 0, "биржа": 0})
                s["реклам"] += 1
                s["биржа"] += int(exch)
                price = en.get("price_rub") if en else None
                if price is None:
                    no_price += 1
                    continue
                s["с_ценой"] += 1
                s["сумма_руб"] += price
                if en.get("paid"):
                    s["оплачено_руб"] += en.get("paid_amount_rub") or price
                elif not exch:
                    s["не_оплачено_руб"] += price
                fk = en.get("fmt") or "без формата"
                f = by_fmt.setdefault(fk, {"реклам": 0, "сумма_руб": 0})
                f["реклам"] += 1
                f["сумма_руб"] += price
            for s in by_ch.values():
                s["средняя_руб"] = round(s["сумма_руб"] / s["с_ценой"]) if s["с_ценой"] else None
            for f in by_fmt.values():
                f["средняя_руб"] = round(f["сумма_руб"] / f["реклам"])
            ev_by_id = {e["id"]: e for e in ctx["events"]}
            unpaid = []
            for eid, en in entries.items():
                ev = ev_by_id.get(eid)
                if en["status"] not in ACTIVE or ev is None or en.get("paid"):
                    continue
                if ev["date"] > end or self._exchange(ev, en):
                    continue
                if ch_filter and self.channel_of_color(ev["color"]) != ch_filter:
                    continue
                if en.get("price_rub") is None and not en.get("mine"):
                    continue
                unpaid.append({"id": eid, "date": ev["date"],
                               "advertiser": en.get("advertiser") or ev["name"],
                               "channel": self.channel_of_color(ev["color"]),
                               "price_rub": en.get("price_rub")})
            unpaid.sort(key=lambda u: u["date"])
            t0, t7 = today.isoformat(), (today + dt.timedelta(days=7)).isoformat()
            upcoming = [self._view(e, entries.get(e["id"])) for e in ctx["events"]
                        if t0 <= e["date"] <= t7 and
                        (not ch_filter or self.channel_of_color(e["color"]) == ch_filter)]
            upcoming.sort(key=lambda v: (v["date"], v.get("time") or ""))
            gaps = {}
            for ch in ([ch_filter] if ch_filter and ch_filter != "other"
                       else [] if ch_filter else [c["key"] for c in self.cfg["channels"]]):
                free = []
                for i in range(14):
                    d = (today + dt.timedelta(days=i)).isoformat()
                    if not self._busy(ctx["events"], ch, d):
                        free.append(d)
                gaps[ch] = free
            out = {"from": start, "to": end, "по_каналам": by_ch, "по_форматам": by_fmt,
                   "реклам_без_цены": no_price, "не_оплачено": unpaid[:50],
                   "ближайшие_7_дней": upcoming[:40], "свободные_дни_14_дней": gaps}
            if ctx["changes"]:
                out["сверка"] = ctx["changes"]
            return out
