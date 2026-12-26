"""Генерация одного изображения или серии по запросу пользователя."""

from __future__ import annotations

from collections.abc import Callable

import base64
import binascii
import contextlib
import fcntl
import hashlib
import http.client
import json
import os
import re
import secrets
import stat
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path

import content

MODULE_DIR = Path(__file__).resolve().parent
HEATHER_HOME = MODULE_DIR.parent.parent           # heather/workshop/<модуль> или heather/modules/<модуль>
GEN_DIR = HEATHER_HOME / "tmp" / "gen"
STATE_DIR = MODULE_DIR / "state"
CONFIG_FILE = MODULE_DIR / "config.json"
KEY_FILE = Path.home() / ".config" / "heather" / "secrets" / "image-gen.key"

API = "https://polza.ai/api/v1"
API_HOSTS = ("polza.ai",)                          # не настраивается: ключ уходит только сюда
ASPECTS = ("1:1", "16:9", "9:16", "4:3", "3:4", "3:2", "2:3")
PROMPT_MAX = 4000
MAX_BATCH = 8                                      # картинок в одном generate_images
POLL_EVERY_SEC = 4
MAX_POLL_ERRORS = 3                                # сбои связи при опросе (не HTTP 4xx)
CREATE_TIMEOUT_SEC = 60
UNKNOWN_PAUSE = 4 * 60
DOWNLOAD_TIMEOUT_SEC = 60
MAX_JSON_BYTES = 1024 * 1024
MAX_IMAGE_BYTES = 20 * 1024 * 1024
JOURNAL_MAX_BYTES = 256 * 1024
UA = "heather-image-gen/1.4"
VERSION = "1.5.0"
MODELS_PATH = "/models?type=image"                 # список моделей: бесплатно, без генерации
MODELS_TTL_SEC = 3600                              # свежий кэш списка для generate_image
MODELS_STALE_SEC = 86400                           # старый кэш — только если polza.ai недоступна
MAX_MODELS = 300
MEDIA_ENDPOINT = "/api/v1/media"
SEED_MAX = 4294967295                              # 32 бита без знака: шире не принимает ни одна модель
IMAGE_EXTS = (".png", ".jpg", ".webp")
META_EXT = ".json"                                 # описание картинки рядом с ней, то же имя

DONE = ("completed", "success", "succeeded", "done")
FAILED = ("failed", "error", "cancelled", "canceled", "rejected")

DEFAULTS = {
    "per_hour": 5,
    "per_day": 20,
    "keep_days": 14,
    "poll_timeout_sec": 300,
    "model": "openai/gpt-image-2.5-flare",
    "resolution": "1K",
    "image_hosts": ["polza.ai"],
    "proxy": "",
    "blocked_names": [],
    "allowed_names": [],
}

FUNDS_MSG = "На счёте polza.ai не хватает денег: пока хозяин не пополнит баланс, картинок не будет."
_FUNDS_RE = re.compile(r"insufficient|not enough|balance|funds|payment required|credits? (?:exhausted|"
                       r"limit)|недостаточно|не хватает|баланс|пополн|оплат", re.I)
_MODERATION_RE = re.compile(r"moderat|flagged|safety|content policy|forbidden|модерац|запрещ", re.I)
_TASK_ID_RE = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
_HOST_RE = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+")
_PROXY_RE = re.compile(r"http://(127\.0\.0\.1|localhost|\[::1\]):\d{1,5}/?")
_MODEL_RE = re.compile(r"[A-Za-z0-9_./:-]{1,100}")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f​-‏ -‮⁦-⁩]")


class GenError(Exception):
    """Понятная ошибка для Хизер. code — короткая метка для журнала."""

    def __init__(self, code: str, text: str):
        super().__init__(text)
        self.code = code
        self.text = text


class HttpError(Exception):
    def __init__(self, status: int, body: str):
        super().__init__(f"HTTP {status}")
        self.status = status
        self.body = body


class NetError(Exception):
    pass


# --- мелочи --------------------------------------------------------------------------

def redact(text: str, key: str | None) -> str:
    """Убирает ключ (и всё похожее на заголовок Authorization) и делает одну строку."""
    text = str(text)
    if key:
        text = text.replace(key, "***")
    text = re.sub(r"(?i)\b(authorization|bearer)\b[\s:=\"']+(?:bearer\s+)?[^\s\"',}]+", r"\1 ***", text)
    return " ".join(text.split())


def host_ok(url: str, suffixes) -> bool:
    """https, без логина в адресе, порт 443, хост — один из suffixes или его поддомен."""
    try:
        p = urllib.parse.urlsplit(url)
        port = p.port
    except ValueError:
        return False
    if p.scheme != "https" or p.username or p.password or port not in (None, 443):
        return False
    host = (p.hostname or "").rstrip(".")
    if not host:
        return False
    return any(host == s or host.endswith("." + s) for s in suffixes)


def _host_of(url: str) -> str:
    try:
        return (urllib.parse.urlsplit(url).hostname or "?")[:80]
    except ValueError:
        return "?"


def _int(v, default: int, lo: int, hi: int) -> int:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return default
    return max(lo, min(hi, int(v)))


def _strings(v, limit: int = 200) -> list[str]:
    if not isinstance(v, list):
        return []
    return [s.strip() for s in v if isinstance(s, str) and s.strip()][:limit]


def load_config(path: Path = CONFIG_FILE) -> dict:
    """config.json хозяина поверх значений по умолчанию; кривые значения — по умолчанию."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raw = {}
    except (OSError, ValueError):
        raw = {}
    cfg = dict(DEFAULTS)
    for key, maximum in (("per_hour", 1000), ("per_day", 5000)):
        value = raw.get(key)
        cfg[key] = -1 if value == -1 else _int(value, DEFAULTS[key], 0, maximum)
    cfg["keep_days"] = _int(raw.get("keep_days"), DEFAULTS["keep_days"], 1, 365)
    cfg["poll_timeout_sec"] = _int(raw.get("poll_timeout_sec"), DEFAULTS["poll_timeout_sec"], 10, 600)
    for k in ("model", "resolution"):
        v = raw.get(k)
        if isinstance(v, str) and _MODEL_RE.fullmatch(v):
            cfg[k] = v
    hosts = [h.lower().lstrip(".") for h in _strings(raw.get("image_hosts"), 20)]
    hosts = [h for h in hosts if _HOST_RE.fullmatch(h)]
    if hosts:
        cfg["image_hosts"] = hosts
    proxy = raw.get("proxy")
    cfg["proxy"] = proxy if isinstance(proxy, str) and _PROXY_RE.fullmatch(proxy) else ""
    cfg["blocked_names"] = _strings(raw.get("blocked_names"))
    cfg["allowed_names"] = _strings(raw.get("allowed_names"))
    return cfg


# --- ключ ----------------------------------------------------------------------------

def key_problem(path: Path = KEY_FILE) -> str | None:
    """Почему ключ не годится (без чтения содержимого), или None."""
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return f"ключ не найден: положи его в {path}"
    except OSError as e:
        return f"не открывается файл ключа {path}: {e.strerror}"
    if not stat.S_ISREG(st.st_mode):
        return f"{path} — не обычный файл; положи ключ в файл с этим именем"
    if st.st_uid != os.getuid():
        return f"файл ключа {path} принадлежит другому пользователю"
    if st.st_mode & 0o077:
        return f"файл ключа {path} открыт не только хозяину: выполни chmod 600 {path}"
    return None


def read_key(path: Path = KEY_FILE) -> str:
    """Ключ из файла хозяина. Ничего не ищет в других местах и ничего не создаёт."""
    problem = key_problem(path)
    if problem:
        raise GenError("no_key", problem)
    try:
        with open(path, "rb") as f:
            raw = f.read(4097)
    except FileNotFoundError:
        raise GenError("no_key", f"ключ не найден: положи его в {path}") from None
    except OSError as e:
        raise GenError("no_key", f"не читается файл ключа {path}: {e.strerror}") from None
    if len(raw) > 4096:
        raise GenError("bad_key", f"файл ключа {path} слишком большой: в нём должен быть только ключ")
    try:
        key = raw.decode("ascii").strip()
    except UnicodeDecodeError:
        raise GenError("bad_key", f"в файле ключа {path} не только латиница и цифры") from None
    if not key:
        raise GenError("no_key", f"файл ключа пуст: положи ключ в {path}")
    if not re.fullmatch(r"[\x21-\x7e]+", key):
        raise GenError("bad_key", f"в файле ключа {path} должен быть один ключ одной строкой, без пробелов")
    return key


# --- состояние: лимиты и журнал ------------------------------------------------------

class Quota:
    """Учёт запросов к polza.ai: список времён в state.json под flock (state.lock)."""

    HOUR, DAY = 3600, 86400

    def __init__(self, state_dir: Path = STATE_DIR, clock=time.time):
        self.dir = Path(state_dir)
        self.file = self.dir / "state.json"
        self.clock = clock

    @contextlib.contextmanager
    def _locked(self):
        self.dir.mkdir(parents=True, exist_ok=True)
        with open(self.dir / "state.lock", "a") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lk, fcntl.LOCK_UN)

    def _load(self, now: float) -> list[float]:
        try:
            data = json.loads(self.file.read_text(encoding="utf-8"))
            items = data.get("requests", []) if isinstance(data, dict) else []
        except (OSError, ValueError):
            items = []
        # старше суток не нужны; «из будущего» дальше часа — сбой часов, выкидываем
        return sorted(float(t) for t in items if isinstance(t, (int, float)) and not isinstance(t, bool)
                      and now - self.DAY < t <= now + self.HOUR)

    def _save(self, items: list[float]) -> None:
        tmp = self.file.with_suffix(".tmp")
        tmp.write_text(json.dumps({"requests": items}), encoding="utf-8")
        os.replace(tmp, self.file)

    def usage(self) -> tuple[int, int]:
        now = self.clock()
        with self._locked():
            items = self._load(now)
        return sum(1 for t in items if t > now - self.HOUR), len(items)

    def reserve(self, per_hour: int, per_day: int) -> float:
        if per_hour == 0 or per_day == 0:
            raise GenError("disabled", "генерация выключена хозяином: per_hour или per_day в config.json равен 0")
        now = self.clock()
        with self._locked():
            items = self._load(now)
            hour = [t for t in items if t > now - self.HOUR]
            if per_hour > 0 and len(hour) >= per_hour:
                wait = self._wait(hour, per_hour, self.HOUR, now)
                raise GenError("limit_hour", f"лимит: не больше {per_hour} картинок в час, "
                                             f"следующая — через {wait} мин")
            if per_day > 0 and len(items) >= per_day:
                wait = self._wait(items, per_day, self.DAY, now)
                raise GenError("limit_day", f"лимит: не больше {per_day} картинок в сутки, "
                                            f"следующая — через {self._human(wait)}")
            items.append(now)
            self._save(items)
        return now

    def release(self, token: float) -> None:
        """Снять бронь: polza.ai отказала до начала работы (HTTP 4xx), денег не взяла."""
        with self._locked():
            items = self._load(self.clock())
            if token in items:
                items.remove(token)
                self._save(items)

    @staticmethod
    def _wait(items: list[float], limit: int, window: int, now: float) -> int:
        if len(items) < limit:
            return 0
        free_at = items[len(items) - limit] + window
        return max(1, int((free_at - now + 59) // 60))

    @staticmethod
    def _human(minutes: int) -> str:
        return f"{minutes} мин" if minutes < 60 else f"{minutes // 60} ч {minutes % 60} мин"


class Journal:
    """state/journal.log: время, длина описания, стороны, модель, результат. Без текстов."""

    def __init__(self, path: Path, clock=time.time):
        self.path = Path(path)
        self.clock = clock
        self._lock = threading.Lock()          # картинки пачки рисуются в потоках

    def write(self, prompt_len: int, aspect: str, result: str, model: str = "") -> None:
        with self._lock:
            self._write(prompt_len, aspect, result, model)

    def _write(self, prompt_len: int, aspect: str, result: str, model: str = "") -> None:
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.clock()))
        model_part = f"\tmodel={model}" if model else ""
        line = f"{stamp}\tlen={prompt_len}\taspect={aspect}{model_part}\t{result}\n"
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if self.path.exists() and self.path.stat().st_size > JOURNAL_MAX_BYTES:
                tail = self.path.read_bytes()[-JOURNAL_MAX_BYTES // 2:]
                tail = tail[tail.find(b"\n") + 1:]
                tmp = self.path.with_suffix(".tmp")
                tmp.write_bytes(tail)
                os.replace(tmp, self.path)
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(line)
        except OSError:
            pass


# --- сеть ----------------------------------------------------------------------------

class _ForbiddenRedirect(Exception):
    pass


class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    """Редирект — только туда же, куда можно и без него (https + разрешённый хост)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        allowed = getattr(req, "allowed_hosts", ())
        newurl = urllib.parse.urljoin(req.full_url, newurl)
        if not host_ok(newurl, allowed):
            raise _ForbiddenRedirect(_host_of(newurl))
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None:
            new.allowed_hosts = allowed
            if _host_of(newurl) != _host_of(req.full_url):
                new.remove_header("Authorization")
        return new


class Net:
    """Настоящая сеть (urllib). Хосты проверяет и здесь, и в Generator.

    По умолчанию — напрямую, мимо HTTPS_PROXY из окружения (polza.ai — российский сервис);
    proxy в config.json — только локальный http://127.0.0.1:порт.
    """

    def __init__(self, proxy: str = ""):
        proxies = {"https": proxy, "http": proxy} if proxy else {}
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler(proxies), _SafeRedirect())

    def fetch(self, method: str, url: str, *, headers: dict, body: bytes | None, timeout: float,
              max_bytes: int, allowed_hosts) -> bytes:
        if not host_ok(url, allowed_hosts):
            raise NetError(f"адрес запрещён: {_host_of(url)}")
        req = urllib.request.Request(url, data=body, method=method, headers=headers)
        req.allowed_hosts = tuple(allowed_hosts)
        try:
            with self.opener.open(req, timeout=timeout) as resp:
                data = resp.read(max_bytes + 1)
        except urllib.error.HTTPError as e:
            try:
                text = e.read(2000).decode("utf-8", "replace")
            except OSError:
                text = ""
            raise HttpError(e.code, text) from None
        except _ForbiddenRedirect as e:
            raise NetError(f"перенаправление на запрещённый адрес {e}") from None
        except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError, ValueError) as e:
            reason = getattr(e, "reason", None) or e
            raise NetError(f"нет связи: {type(reason).__name__}: {reason}") from None
        if len(data) > max_bytes:
            raise NetError("ответ слишком большой")
        return data


# --- список моделей ------------------------------------------------------------------
#
# GET /models?type=image отдаёт модели изображений с параметрами и ценой (top_provider.pricing).
# Из ответа берём только то, что нужно, и в проверенном виде (запись модели ниже):
#   id, name; text2img — рисует по одному описанию (не апскейлер, которому нужна картинка);
#   send_aspect / aspects — передавать ли aspect_ratio и какие значения можно (None — любые);
#   send_resolution / resolutions — то же для image_resolution; prompt_max — длина описания;
#   price — {"currency", "per_request", "tiers": [[условия], цена], "per_million"}.

def _clean(v, limit: int = 80) -> str:
    """Строка из ответа провайдера: одна строка, без управляющих символов, коротко."""
    if not isinstance(v, str):
        return ""
    return " ".join(_CTRL_RE.sub(" ", v).split())[:limit]


def _num(v) -> float | None:
    """Неотрицательное конечное число из числа или строки ("2.50"), иначе None."""
    if isinstance(v, bool) or not isinstance(v, (int, float, str)):
        return None
    try:
        x = float(v)
    except (ValueError, OverflowError):
        return None
    return x if 0 <= x < 1e9 else None                 # NaN и бесконечность тоже отсекаются


def _money(x: float, currency: str = "RUB") -> str:
    """4.0 → «4 ₽», 2.5 → «2,5 ₽»."""
    s = f"{x:.2f}".rstrip("0").rstrip(".").replace(".", ",")
    return s + (" ₽" if currency == "RUB" else f" {currency}")


def _values(v, limit: int = 60) -> list[str] | None:
    if not isinstance(v, list):
        return None
    out = [str(x) for x in v if isinstance(x, (str, int)) and not isinstance(x, bool)]
    return [s for s in (_clean(s, 20) for s in out) if s][:limit]


def _parse_price(pricing) -> dict | None:
    if not isinstance(pricing, dict):
        return None
    cur = pricing.get("currency")
    tiers = []
    raw_tiers = pricing.get("tiers")
    if isinstance(raw_tiers, list):
        for t in raw_tiers[:200]:
            if not isinstance(t, dict):
                continue
            cost = _num(t.get("cost_rub", t.get("cost")))
            conds = t.get("conditions")
            conds = [_clean(c, 60) for c in conds if isinstance(c, str)][:10] if isinstance(conds, list) else []
            if cost is not None:
                tiers.append([conds, cost])
    per_million = _num(pricing.get("image_output_per_million"))
    if per_million is None:
        per_million = _num(pricing.get("completion_per_million"))
    return {"currency": _clean(cur, 8) if isinstance(cur, str) else "RUB",
            "per_request": _num(pricing.get("per_request")), "tiers": tiers, "per_million": per_million}


def parse_model(m) -> dict | None:
    """Запись модели из ответа /models или None, если это не модель изображений для /media."""
    if not isinstance(m, dict) or m.get("type") != "image":
        return None
    mid = m.get("id")
    if not isinstance(mid, str) or not _MODEL_RE.fullmatch(mid):
        return None
    endpoints = m.get("endpoints")
    if isinstance(endpoints, list) and MEDIA_ENDPOINT not in endpoints:
        return None
    rec = {"id": mid, "name": _clean(m.get("name")) or mid, "text2img": True,
           "send_aspect": True, "aspects": None, "send_resolution": True, "resolutions": None,
           "prompt_max": None, "price": None, "seed": False, "seed_range": None}
    params = m.get("parameters")
    if isinstance(params, dict):                       # параметры известны — шлём только их
        images = params.get("images") if isinstance(params.get("images"), dict) else {}
        needs_image = images.get("required") is True or (_num(images.get("min")) or 0) >= 1
        rec["text2img"] = "prompt" in params and not needs_image
        prompt = params.get("prompt") if isinstance(params.get("prompt"), dict) else {}
        pm = prompt.get("max_length")
        if isinstance(pm, int) and not isinstance(pm, bool) and pm > 0:
            rec["prompt_max"] = pm
        for name, send, values in (("aspect_ratio", "send_aspect", "aspects"),
                                   ("image_resolution", "send_resolution", "resolutions")):
            rec[send] = name in params
            p = params.get(name)
            if isinstance(p, dict):
                rec[values] = _values(p.get("values"))
        rec["seed"] = "seed" in params                 # seed шлём только тем, кто его объявил
        sp = params.get("seed")
        if isinstance(sp, dict):
            lo, hi = sp.get("min"), sp.get("max")
            lo = lo if isinstance(lo, int) and not isinstance(lo, bool) else 0
            hi = hi if isinstance(hi, int) and not isinstance(hi, bool) else SEED_MAX
            lo, hi = max(0, lo), min(SEED_MAX, hi)
            if (lo, hi) != (0, SEED_MAX) and lo <= hi:
                rec["seed_range"] = [lo, hi]
    top = m.get("top_provider")
    rec["price"] = _parse_price(top.get("pricing")) if isinstance(top, dict) else None
    return rec


def _rec_ok(r) -> bool:
    """Запись из своего кэша выглядит как запись parse_model (кэш мог побиться)."""
    return (isinstance(r, dict) and isinstance(r.get("id"), str) and bool(_MODEL_RE.fullmatch(r["id"]))
            and isinstance(r.get("name"), str) and all(isinstance(r.get(k), bool) for k in
                                                       ("text2img", "send_aspect", "send_resolution"))
            and all(r.get(k) is None or (isinstance(r[k], list) and all(isinstance(x, str) for x in r[k]))
                    for k in ("aspects", "resolutions"))
            and (r.get("prompt_max") is None or (isinstance(r["prompt_max"], int)
                                                 and not isinstance(r["prompt_max"], bool)))
            and (r.get("price") is None or isinstance(r["price"], dict))
            and isinstance(r.get("seed"), bool)            # кэш версии 1.1 без seed — перезапросить
            and (r.get("seed_range") is None
                 or (isinstance(r["seed_range"], list) and len(r["seed_range"]) == 2
                     and all(isinstance(x, int) and not isinstance(x, bool) for x in r["seed_range"]))))


def media_input(rec: dict | None, prompt: str, aspect: str, resolution: str,
                seed: int | None = None) -> dict:
    """input для POST /media. Без записи (модель по умолчанию) — как всегда: все три поля.
    seed — только если модель объявила его в списке моделей (rec["seed"])."""
    inp = {"prompt": prompt}
    if rec is None or rec["send_aspect"]:
        inp["aspect_ratio"] = aspect
    if rec is None or (rec["send_resolution"] and (rec["resolutions"] is None
                                                   or resolution in rec["resolutions"])):
        inp["image_resolution"] = resolution
    if seed is not None and rec is not None and rec.get("seed"):
        inp["seed"] = seed
    return inp


def seed_models(models: list) -> list[str]:
    """id моделей из списка, которые рисуют по описанию и принимают seed."""
    return [r["id"] for r in models if r.get("seed") and r["text2img"]]


def check_seed(rec: dict, seed: int, models: list) -> None:
    """Принимает ли модель seed и подходит ли число — до брони и до денег."""
    mid = rec["id"]
    if not rec.get("seed"):
        can = seed_models(models)
        raise GenError("no_seed", f"модель {mid} не принимает seed (по списку моделей polza.ai). "
                                  f"seed принимают: {', '.join(can) if can else 'сейчас ни одна'}. "
                                  f"Убери seed или выбери одну из этих моделей.")
    rng = rec.get("seed_range")
    if rng and not rng[0] <= seed <= rng[1]:
        raise GenError("bad_seed", f"для модели {mid} seed — целое от {rng[0]} до {rng[1]}")


def check_model(rec: dict, prompt: str, aspect: str) -> None:
    """Подходит ли модель под этот вызов — до брони и до денег."""
    mid = rec["id"]
    if not rec["text2img"]:
        raise GenError("bad_model", f"модель {mid} не рисует по одному описанию (ей нужна исходная "
                                    f"картинка); выбери другую в image_gen_models")
    if rec["send_aspect"] and rec["aspects"] is not None and aspect not in rec["aspects"]:
        can = [a for a in ASPECTS if a in rec["aspects"]]
        raise GenError("bad_aspect", f"модель {mid} не рисует в соотношении {aspect}; можно: "
                                     f"{', '.join(can) if can else 'ни одно из тех, что принимает инструмент'}")
    if rec["prompt_max"] and len(prompt) > rec["prompt_max"]:
        raise GenError("bad_args", f"для модели {mid} описание не длиннее {rec['prompt_max']} символов "
                                   f"({len(prompt)}); сократи")


def price_text(price: dict | None, sent: dict) -> str:
    """Цена одной картинки словами. sent — какие условия тарифа модуль передаст (image_resolution)."""
    if not price:
        return "цену API не отдаёт"
    cur = price.get("currency") or "RUB"

    def money(x: float) -> str:
        return _money(x, cur)

    per = _num(price.get("per_request"))
    if per is not None:
        return f"{money(per)} за картинку"
    tiers = [(t[0], _num(t[1])) for t in price.get("tiers") or []
             if isinstance(t, list) and len(t) == 2 and isinstance(t[0], list)]
    tiers = [(c, x) for c, x in tiers if x is not None]
    if tiers:
        lo, hi = min(x for _, x in tiers), max(x for _, x in tiers)

        def fits(cond: str) -> bool:
            k, _, v = cond.partition("=")
            return sent.get(k) == v

        fitting = [(c, x) for c, x in tiers if all(fits(c1) for c1 in c)]
        if fitting:
            conds, cost = max(fitting, key=lambda t: len(t[0]))
            text = f"{money(cost)} за картинку" + (f" при {', '.join(conds)}" if conds else "")
            if lo != hi:
                text += f" (у модели от {money(lo)} до {money(hi)}, смотря по параметрам)"
            return text
        return f"от {money(lo)} до {money(hi)} за картинку, смотря по параметрам"
    pm = _num(price.get("per_million"))
    if pm is not None:
        return f"по токенам: {money(pm)} за 1 млн токенов ответа, цена картинки заранее не известна"
    return "цену API не отдаёт"


class Catalog:
    """Список моделей изображений polza.ai с кэшем в state/models.json.

    Запрос бесплатный и без ключа: Authorization сюда не отправляется вовсе.
    """

    def __init__(self, state_dir: Path = STATE_DIR, clock=time.time):
        self.file = Path(state_dir) / "models.json"
        self.clock = clock

    def _read_cache(self) -> tuple[float, list] | None:
        try:
            data = json.loads(self.file.read_text(encoding="utf-8"))
            t, models = float(data["fetched_at"]), data["models"]
        except (OSError, ValueError, KeyError, TypeError):
            return None
        if not isinstance(models, list) or not models or not all(_rec_ok(r) for r in models):
            return None
        if t > self.clock() + 3600:                        # из будущего — сбой часов
            return None
        return t, models

    def _write_cache(self, models: list) -> None:
        try:
            self.file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.file.with_name(f".models.{os.getpid()}.tmp")
            tmp.write_text(json.dumps({"fetched_at": self.clock(), "models": models}, ensure_ascii=False),
                           encoding="utf-8")
            os.replace(tmp, self.file)
        except OSError:
            pass

    def fetch(self, net) -> list:
        raw = net.fetch("GET", API + MODELS_PATH,
                        headers={"Accept": "application/json", "Accept-Language": "ru", "User-Agent": UA},
                        body=None, timeout=30, max_bytes=MAX_JSON_BYTES, allowed_hosts=API_HOSTS)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise GenError("models", "polza.ai прислала список моделей не в JSON") from None
        items = data.get("data") if isinstance(data, dict) else data
        if not isinstance(items, list):
            raise GenError("models", "polza.ai прислала непонятный список моделей")
        models, seen = [], set()
        for m in items[:MAX_MODELS]:
            rec = parse_model(m)
            if rec and rec["id"] not in seen:
                seen.add(rec["id"])
                models.append(rec)
        if not models:
            raise GenError("models", "в списке polza.ai нет ни одной модели изображений")
        return models

    def get(self, net, fresh: bool = False) -> tuple[list, str, bool]:
        """(модели, пометка о кэше, взято ли из кэша). fresh — всегда спросить polza.ai."""
        now = self.clock()
        cache = self._read_cache()
        if not fresh and cache and now - cache[0] < MODELS_TTL_SEC:
            return cache[1], "", True
        try:
            models = self.fetch(net)
        except (HttpError, NetError, GenError) as e:
            why = (f"HTTP {e.status}" if isinstance(e, HttpError)
                   else e.text if isinstance(e, GenError) else str(e))
            why = redact(why, None)[:150]
            if cache and now - cache[0] < MODELS_STALE_SEC:
                age = max(1, int((now - cache[0]) // 60))
                return cache[1], (f"Список взят из кэша {age} мин назад: обновить не вышло ({why})."), True
            raise GenError("models", f"не получила список моделей polza.ai ({why}); "
                                     f"без списка рисую только моделью по умолчанию") from None
        self._write_cache(models)
        return models, "", False

    def find(self, net, model_id: str) -> dict:
        models, _, cached = self.get(net)
        rec = next((r for r in models if r["id"] == model_id), None)
        if rec is None and cached:                          # в кэше нет — вдруг модель новая
            with contextlib.suppress(GenError):
                models, _, _ = self.get(net, fresh=True)
                rec = next((r for r in models if r["id"] == model_id), None)
        if rec is None:
            raise GenError("bad_model", f"модели {model_id} нет среди моделей изображений polza.ai; "
                                        f"список — image_gen_models")
        return rec


# --- генерация -----------------------------------------------------------------------

def _find_image(obj, depth: int = 0) -> tuple:
    """('url', адрес) или ('b64', данные): сначала data[0], потом где угодно в ответе."""
    if depth > 8:
        return ()
    if isinstance(obj, dict):
        data = obj.get("data")
        if isinstance(data, list) and data and isinstance(data[0], dict):
            found = _find_image(data[0], depth + 1)
            if found:
                return found
        for k in ("url", "image_url"):
            v = obj.get(k)
            if isinstance(v, str) and v.startswith(("https://", "http://")):
                return "url", v
        for k in ("b64_json", "b64", "base64"):
            if isinstance(obj.get(k), str) and obj[k]:
                return "b64", obj[k]
        for v in obj.values():
            found = _find_image(v, depth + 1)
            if found:
                return found
    elif isinstance(obj, list):
        for v in obj:
            found = _find_image(v, depth + 1)
            if found:
                return found
    return ()


def image_ext(data: bytes) -> str:
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if data[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    raise GenError("not_image", "в ответе polza.ai не картинка (не PNG/JPEG/WebP)")


@dataclass
class Charge:
    # Before the POST no paid operation has been attempted. A transport failure leaves None.
    rubles: Decimal | None = Decimal(0)
    submitted: bool = False
    waiting: str | None = None
    accepted_id: str | None = None
    on_accept: Callable[[str], None] | None = None

    def from_terminal(self, response: dict) -> None:
        usage = response.get("usage")
        if not isinstance(usage, dict):
            return
        raw = usage.get("cost_rub")
        if raw is None and usage.get("currency") == "RUB":
            raw = usage.get("cost")
        if type(raw) not in (int, str) or len(str(raw)) > 40:
            return
        try:
            amount = Decimal(raw)
        except InvalidOperation:
            return
        if (amount.is_finite() and 0 <= amount < 10**9 and
                amount.as_tuple().exponent >= -18):
            self.rubles = amount if amount else Decimal(0)


class Generator:
    def __init__(self, *, key_file: Path = KEY_FILE, gen_dir: Path = GEN_DIR,
                 state_dir: Path = STATE_DIR, config_file: Path = CONFIG_FILE, net=None,
                 clock=time.time, monotonic=time.monotonic, sleep=time.sleep):
        self.key_file = Path(key_file)
        self.gen_dir = Path(gen_dir)
        self.state_dir = Path(state_dir)
        self.config_file = Path(config_file)
        self._net = net
        self.clock, self.monotonic, self.sleep = clock, monotonic, sleep
        self.quota = Quota(self.state_dir, clock)
        self.journal = Journal(self.state_dir / "journal.log", clock)
        self.catalog = Catalog(self.state_dir, clock)
        # картинки пачки рисуются в потоках: список моделей и уборку папки — по одному
        self._catalog_lock = threading.Lock()
        self._cleanup_lock = threading.Lock()
        self._save_lock = threading.Lock()

    def config(self) -> dict:
        return load_config(self.config_file)

    def net(self, cfg: dict):
        return self._net if self._net is not None else Net(cfg["proxy"])

    # --- уборка ---

    def cleanup(self, keep_days: int | None = None) -> int:
        """Удаляет из tmp/gen файлы старше keep_days. Только файлы и ссылки, не папки.
        Вместе с картинкой удаляется её описание (то же имя, .json), даже если оно моложе."""
        with self._cleanup_lock:
            for stamp in self.state_dir.glob("uncertain-*.stamp"):
                # Only remove stale markers while holding their corresponding submit lock.
                try:
                    if self.clock() - stamp.stat().st_mtime > 86400:
                        lock = self.state_dir / ("submit-" + stamp.stem[len("uncertain-"):] + ".lock")
                        with lock.open("a") as handle:
                            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                            if not self._cooldown(stamp):
                                stamp.unlink(missing_ok=True)
                            lock.unlink(missing_ok=True)
                except OSError:
                    continue
            return self._cleanup(keep_days)

    def _cleanup(self, keep_days: int | None = None) -> int:
        days = keep_days if keep_days is not None else self.config()["keep_days"]
        border = self.clock() - days * 86400
        removed = 0
        try:
            entries = list(os.scandir(self.gen_dir))
        except OSError:
            return 0
        for e in entries:
            try:
                st = e.stat(follow_symlinks=False)
                if not ((stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode)) and st.st_mtime < border):
                    continue
                os.unlink(e.path)
                removed += 1
            except OSError:
                continue
            name, ext = os.path.splitext(e.name)
            if ext.lower() in IMAGE_EXTS:
                removed += self._unlink_meta(self.gen_dir / (name + META_EXT))
        return removed

    @staticmethod
    def _unlink_meta(meta: Path) -> int:
        """Удалить описание картинки, если это файл или ссылка (не папка). 1 — удалено."""
        try:
            st = os.lstat(meta)
            if stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode):
                os.unlink(meta)
                return 1
        except OSError:
            pass
        return 0

    # --- сводка ---

    def _cooldown(self, path):
        try:
            age = self.clock() - path.stat().st_mtime
        except FileNotFoundError:
            return 0
        return max(0, int(UNKNOWN_PAUSE - max(age, 0) + 0.999))

    def status(self) -> str:
        waiting = [str(row["id"]) for _, row in self._pending() if row.get("id")]
        message = self._status()
        if waiting:
            message += "\nПроверь image_gen_status с task_id для задач " + ", ".join(waiting[:20])
        pauses = [self._cooldown(p) for p in self.state_dir.glob("uncertain-*.stamp")]
        if any(pauses):
            message += f"\nОплата не подтверждена. Пауза для таких же кадров до {max(pauses)} с."
        return message

    def _status(self) -> str:
        cfg = self.config()
        hour, day = self.quota.usage()
        problem = key_problem(self.key_file)
        key = "ключ на месте" if not problem else problem
        try:
            files = sum(1 for e in os.scandir(self.gen_dir) if e.is_file(follow_symlinks=False)
                        and os.path.splitext(e.name)[1].lower() in IMAGE_EXTS)
        except OSError:
            files = 0
        def usage(count, limit):
            return f"{count} (без лимита)" if limit == -1 else f"{count} из {limit}"
        return (f"{key}. Запросов за последний час: {usage(hour, cfg['per_hour'])}, за сутки: "
                f"{usage(day, cfg['per_day'])}. Картинки в {self.gen_dir} (сейчас {files}, рядом с каждой новой — "
                f"описание .json), хранятся {cfg['keep_days']} дн. Модель по умолчанию {cfg['model']}, {cfg['resolution']}; "
                f"другие модели и цены — image_gen_models.")

    def models_text(self) -> tuple[bool, str]:
        """(успех, список моделей изображений с ценами). Бесплатно, без ключа; не бросает."""
        try:
            cfg = self.config()
            models, note, _ = self.catalog.get(self.net(cfg), fresh=True)
        except GenError as e:
            return False, redact(e.text, None)
        except Exception as e:  # noqa: BLE001
            return False, f"не получилось собрать список моделей: {type(e).__name__}"
        default = cfg["model"]
        usable = [r for r in models if r["text2img"]]
        usable.sort(key=lambda r: r["id"] != default)       # модель по умолчанию — первой
        other = [r["id"] for r in models if not r["text2img"]]
        lines = [f"Модели изображений polza.ai, которые рисуют по описанию: {len(usable)}. Цена — как "
                 f"её отдаёт API, за одну картинку с настройками модуля ({cfg['resolution']}, если "
                 f"модель понимает разрешение)."]
        for r in usable:
            sent = {"image_resolution": cfg["resolution"]} if "image_resolution" in media_input(
                r, "", "1:1", cfg["resolution"]) else {}
            if not r["send_aspect"]:
                sides = "стороны выбирает сама"
            elif r["aspects"] is None:
                sides = "стороны: любые из " + ", ".join(ASPECTS)
            else:
                can = [a for a in ASPECTS if a in r["aspects"]]
                sides = "стороны: " + (", ".join(can) if can else "нет общих с инструментом")
            mark = " [по умолчанию]" if r["id"] == default else ""
            seed = "; принимает seed" if r.get("seed") else ""
            lines.append(f"• {r['id']} — {r['name']}{mark}: {price_text(r['price'], sent)}; {sides}{seed}")
        if not any(r["id"] == default for r in usable):
            lines.append(f"Модели по умолчанию {default} в этом списке нет; без model модуль всё равно "
                         f"рисует ею, как раньше.")
        seeded = seed_models(models)
        lines.append("seed принимают: " + (", ".join(seeded) if seeded else "ни одна модель из списка")
                     + "; с другими моделями вызов с seed отклоняется без оплаты.")
        if other:
            lines.append("Не рисуют по одному описанию (нужна исходная картинка): " + ", ".join(other[:30]))
        lines.append('Выбрать модель: generate_image(prompt, aspect, model="id"). Без model — модель по '
                     'умолчанию. Этот список ничего не рисует и денег не тратит.')
        if note:
            lines.append(note)
        return True, "\n".join(lines)

    # --- главный вызов ---

    def run(self, prompt, aspect="1:1", model=None, seed=None, brief: bool = False, *,
            charge: Charge | None = None) -> tuple[bool, str]:
        """(успех, текст для Хизер). Никогда не бросает; ключа в тексте нет.
        brief — короткий ответ для пачки (run_many): без повторяющихся подсказок."""
        plen = len(prompt) if isinstance(prompt, str) else 0
        asp = aspect if isinstance(aspect, str) and aspect in ASPECTS else "?"
        mid = "?"
        key = None
        if charge is None:
            charge = Charge()
        try:
            self.cleanup()
            cfg = self.config()
            mid = self._pick_model(model, cfg)
            prompt, aspect = self._validate(prompt, aspect, cfg)
            seed = self._pick_seed(seed)
            key = read_key(self.key_file)
            rec = None
            # не по умолчанию — только из списка polza.ai; с seed — тоже по списку: принимает ли его модель
            if mid != cfg["model"] or seed is not None:
                net = self.net(cfg)
                with self._catalog_lock:
                    rec = self.catalog.find(net, mid)
                    models = self.catalog.get(net)[0] if seed is not None else []
                check_model(rec, prompt, aspect)
                if seed is not None:
                    check_seed(rec, seed, models)
            inp = media_input(rec, prompt, aspect, cfg["resolution"], seed)
            path, task_id = self._generate(key, mid, inp, cfg, charge)
            cost = float(charge.rubles) if charge.rubles is not None else None
            exact = format(charge.rubles.normalize(), "f") if charge.rubles is not None else None
        except GenError as e:
            self.journal.write(plen, asp, redact(e.code, key), mid)
            return False, redact(e.text, key)
        except Exception as e:  # noqa: BLE001 — ничего не должно уронить сервер или показать ключ
            self.journal.write(plen, asp, f"crash {type(e).__name__}", mid)
            return False, redact(f"внутренняя ошибка модуля: {type(e).__name__}: {e}", key)[:300]
        meta = self._write_meta(path, {
            "file": path.name,
            "created": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(self.clock())),
            "model": mid,
            "prompt": prompt,
            "aspect": aspect,
            "aspect_sent": "aspect_ratio" in inp,
            "resolution": inp.get("image_resolution"),
            "seed": inp.get("seed"),
            "cost_rub": cost,
            "cost_rub_exact": exact,
            "task_id": task_id,
            "module_version": VERSION,
        })
        self.journal.write(plen, asp, f"ok {path.name}" + ("" if meta else " meta_failed"), mid)
        sides = f"соотношение {aspect}" if "aspect_ratio" in inp else "соотношение сторон выбрала модель"
        seed_part = f", seed {inp['seed']}" if "seed" in inp else ""
        spent = f", списано {exact.replace('.', ',')} ₽" if exact is not None else ""
        if brief:
            return True, (f"готово: {path} [img:tmp/gen/{path.name}] (модель {mid}, {sides}{seed_part}{spent})"
                          + (f"; описание: {meta}" if meta else "; описание рядом не сохранилось"))
        about = (f" Описание (промт, модель, параметры, цена): {meta}." if meta
                 else " Описание рядом не сохранилось (ошибка записи), картинка цела.")
        return True, (f"Готово: {path} (модель {mid}, {sides}{seed_part}{spent}).{about} "
                      f"Вставь в ответ [img:tmp/gen/{path.name}] или приложи через send_file. "
                      f"Временные файлы удалятся через "
                      f"{cfg['keep_days']} дн.")

    def run_many(self, images, *, charges: list[Charge] | None = None, on_accept=None) -> tuple[bool, str]:
        """Несколько картинок одним вызовом: все рисуются одновременно, каждая — как в run()
        (свои проверки, своя бронь в лимитах, свой файл и описание). Ответ — по порядку.
        Успех, если получилась хотя бы одна."""
        if not isinstance(images, list) or not images:
            return False, ("images — список картинок: [{\"prompt\": \"…\", \"aspect\": \"2:3\"}, …], "
                           f"от 1 до {MAX_BATCH}")
        if len(images) > MAX_BATCH:
            return False, (f"в одном вызове не больше {MAX_BATCH} картинок, а прислано {len(images)}: "
                           f"раздели на несколько вызовов")
        if not all(isinstance(i, dict) for i in images):
            return False, "каждая картинка в images — объект с prompt (и, если нужно, aspect, model, seed)"

        rows = [Charge(on_accept=on_accept) for _ in images]
        if charges is not None:
            charges.extend(rows)

        def one(item: dict, charge: Charge) -> tuple[bool, str]:
            return self.run(item.get("prompt"), item.get("aspect", "1:1"), item.get("model"),
                            item.get("seed"), brief=True, charge=charge)

        t0 = self.monotonic()
        if len(images) == 1:
            results = [one(images[0], rows[0])]
        else:
            with ThreadPoolExecutor(max_workers=len(images), thread_name_prefix="image-gen") as pool:
                results = list(pool.map(one, images, rows))
        done = sum(1 for ok, _ in results if ok)
        took = int(self.monotonic() - t0)
        lines = [f"{i}) {text if ok else 'не получилось: ' + text}"
                 for i, (ok, text) in enumerate(results, 1)]
        head = (f"Готово {done} из {len(results)} (рисовались одновременно, {took} с)."
                if len(results) > 1 else ("Готово." if done else "Не получилось."))
        tail = ""
        if done:
            tail = ("\nСкопируй метки готовых кадров в ответ или приложи файлы через send_file. "
                    f"Временные файлы удалятся через {self.config()['keep_days']} дн.")
        if done < len(results):
            tail += "\nНеудавшиеся сама не повторяла; тот же запрос сразу не повторяй и ты."
        return done > 0, head + "\n" + "\n".join(lines) + tail

    @staticmethod
    def _pick_seed(seed) -> int | None:
        if seed is None:
            return None
        if isinstance(seed, float) and seed.is_integer():
            seed = int(seed)
        if isinstance(seed, bool) or not isinstance(seed, int) or not 0 <= seed <= SEED_MAX:
            raise GenError("bad_args", f"seed — целое число от 0 до {SEED_MAX}, или не указывай его")
        return seed

    def _write_meta(self, image: Path, meta: dict) -> Path | None:
        """Описание картинки рядом с ней: то же имя, .json, права 600. None — не вышло."""
        path = image.with_suffix(META_EXT)
        tmp = self.gen_dir / f".{path.name}.part"
        try:
            data = json.dumps(meta, ensure_ascii=False, indent=1).encode("utf-8")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            os.replace(tmp, path)
        except (OSError, ValueError, TypeError):
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            return None
        return path

    @staticmethod
    def _pick_model(model, cfg) -> str:
        if model is None or (isinstance(model, str) and not model.strip()):
            return cfg["model"]
        if not isinstance(model, str) or not _MODEL_RE.fullmatch(model.strip()):
            raise GenError("bad_args", "model — id модели polza.ai вроде x-ai/grok-imagine-image; "
                                       "список — image_gen_models")
        return model.strip()

    def _validate(self, prompt, aspect, cfg) -> tuple[str, str]:
        if not isinstance(prompt, str) or not prompt.strip():
            raise GenError("bad_args", "пустое описание картинки")
        prompt = prompt.strip()
        if len(prompt) > PROMPT_MAX:
            raise GenError("bad_args", f"описание длиннее {PROMPT_MAX} символов ({len(prompt)}); сократи")
        if aspect is None or aspect == "":
            aspect = "1:1"
        if not isinstance(aspect, str) or aspect not in ASPECTS:
            raise GenError("bad_args", "aspect — одно из: " + ", ".join(ASPECTS))
        found = content.check(prompt, cfg["blocked_names"], cfg["allowed_names"])
        if found:
            raise GenError(f"refused_{found[0]}", content.refusal(found))
        return prompt, aspect

    def _api(self, net, method: str, path: str, key: str, body: dict | None, timeout: float) -> dict:
        headers = {"Authorization": f"Bearer {key}", "Accept": "application/json", "User-Agent": UA}
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        raw = net.fetch(method, API + path, headers=headers, body=data, timeout=timeout,
                        max_bytes=MAX_JSON_BYTES, allowed_hosts=API_HOSTS)
        try:
            out = json.loads(raw.decode("utf-8"), parse_float=str)
        except (UnicodeDecodeError, ValueError):
            raise GenError("bad_answer", "polza.ai ответила не JSON") from None
        if not isinstance(out, dict):
            raise GenError("bad_answer", "polza.ai ответила непонятным JSON")
        return out

    def _http_error(self, e: HttpError, key: str, stage: str) -> GenError:
        body = redact(e.body, key)
        if e.status == 402 or _FUNDS_RE.search(body):
            return GenError("funds", FUNDS_MSG)
        if e.status in (401, 403):
            return GenError(f"http_{e.status}", f"polza.ai не приняла ключ (HTTP {e.status}): проверь "
                                                f"ключ в {self.key_file}")
        if e.status == 429:
            return GenError("http_429", "polza.ai просит подождать (HTTP 429); попробуй позже")
        if _MODERATION_RE.search(body):
            return GenError("moderated", f"модерация отклонила описание (HTTP {e.status}). Ответ polza.ai: "
                                         f"{body[:300]}. Сама не повторяла; тот же запрос не повторяй, "
                                         f"перефразируй.")
        if 400 <= e.status < 500:
            return GenError(f"http_{e.status}", f"polza.ai отклонила {stage}: HTTP {e.status}: {body[:300]}")
        return GenError(f"http_{e.status}", f"сбой polza.ai при {stage} (HTTP {e.status}); "
                                            f"попробуй позже")

    @staticmethod
    def _error_text(err) -> str:
        """error из ответа polza.ai ({code, message, metadata: {raw, provider_name}}) — как есть, строкой."""
        if isinstance(err, str):
            return err
        if isinstance(err, dict):
            parts = [str(err[k]) for k in ("code", "message") if isinstance(err.get(k), (str, int))]
            meta = err.get("metadata")
            if isinstance(meta, dict):
                if meta.get("raw"):
                    raw = meta["raw"]
                    parts.append(raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False))
                if isinstance(meta.get("provider_name"), str):
                    parts.append(f"провайдер {meta['provider_name']}")
            if parts:
                return "; ".join(parts)
        return json.dumps(err, ensure_ascii=False)

    def _failed(self, resp: dict, key: str) -> GenError:
        err = resp.get("error")
        text = redact(self._error_text(err) if err else json.dumps(resp, ensure_ascii=False), key)[:300]
        if _FUNDS_RE.search(text):
            return GenError("funds", FUNDS_MSG)
        if _MODERATION_RE.search(text):
            return GenError("moderated", f"модерация отклонила описание или картинку. Ответ polza.ai: {text}. "
                                         f"Сама не повторяла; тот же запрос не повторяй, перефразируй.")
        return GenError("failed", f"polza.ai не смогла нарисовать. Ответ: {text}. Сама не повторяла.")

    def _pending(self):
        for path in self.state_dir.glob("waiting-*.json"):
            try:
                job = json.loads(path.read_text())
                if self.clock() - job["time"] < 86400:
                    yield path, job
                else:
                    path.unlink(missing_ok=True)
            except (KeyError, OSError, ValueError, TypeError):
                continue

    def waiting(self, task_id):
        return any(row.get("id") == task_id for _, row in self._pending())

    def resume(self, task_id):
        ok, text, _ = self.recover(task_id)
        return ok, text

    def recover(self, task_id, *, background=False, acknowledge=False):
        """Recover only jobs submitted here. No POST, no reservation, no arbitrary URL."""
        if not isinstance(task_id, str) or not _TASK_ID_RE.fullmatch(task_id) or task_id in (".", ".."):
            return False, "Некорректный номер задачи.", {"state": "missing"}
        job = next(((path, row) for path, row in self._pending() if row.get("id") == task_id), None)
        if not job:
            return False, "Такой незавершённой задачи нет.", {"state": "missing"}
        path, _ = job
        lock = path.with_name(path.name.replace("waiting-", "submit-", 1)).with_suffix(".lock")
        with lock.open("a") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True, "Результат уже проверяется.", {"state": "waiting"}
            try:
                row = next((r for p, r in self._pending() if p == path and r.get("id") == task_id), None)
                if not row:
                    return False, "Задача уже закрыта.", {"state": "missing"}
                if row.get("ready"):
                    if background and acknowledge:
                        path.unlink(missing_ok=True)
                        return True, "Доставлено.", {"state": "delivered"}
                    return True, "Кадр передаётся в чат.", {"state": "ready", "name": row["ready"], "cost": row.get("cost")}
                if acknowledge:
                    return False, "Кадр ещё не готов.", {"state": "waiting"}
                ok, text = self._poll_saved(task_id, path, row, background)
                state = "waiting" if path.exists() else "failed"
                if row.get("ready"):
                    return ok, text, {"state": "ready", "name": row["ready"], "cost": row.get("cost")}
                return ok, text, {"state": state}
            finally:
                lock.unlink(missing_ok=True)

    def _poll_saved(self, task_id, path, row, background):
        key = None
        try:
            key = read_key(self.key_file)
            cfg = self.config()
            net = self.net(cfg)
            resp = self._api(net, "GET", "/media/" + urllib.parse.quote(task_id, safe=""), key, None, 30)
            observed = resp.get("id") or resp.get("taskId") or resp.get("requestId")
            if observed is not None and str(observed) != task_id:
                return False, "Получен ответ для другой задачи."
            status = str(resp.get("status") or ("completed" if _find_image(resp) else "pending")).lower()
            if status in FAILED:
                path.unlink(missing_ok=True)
                raise self._failed(resp, key)
            if status not in DONE:
                return True, f"Задача {task_id} ещё не готова. Проверь статус позже, не отправляй заново."
            found = _find_image(resp)
            if not found:
                path.unlink(missing_ok=True)
                return False, f"Задача {task_id} завершена без картинки. Повторной генерации не было."
            file = self._save(self._image_bytes(net, found, cfg))
            payment = Charge(rubles=None)
            payment.from_terminal(resp)
            row["cost"] = format(payment.rubles, "f") if payment.rubles is not None else None
            self._write_meta(file, {"file": file.name, "task_id": task_id, "model": row["model"],
                                    "cost_rub_exact": row["cost"],
                                    "recovered": True, "module_version": VERSION})
            if background:
                # Удаляем запись только после подтверждения записи сообщения в SQLite.
                tmp = path.with_suffix("." + secrets.token_hex(8))
                try:
                    with tmp.open("x") as out:
                        os.fchmod(out.fileno(), 0o600)
                        json.dump({**row, "ready": file.name}, out)
                        out.flush()
                        os.fsync(out.fileno())
                    os.replace(tmp, path)
                    row["ready"] = file.name
                finally:
                    tmp.unlink(missing_ok=True)
            else:
                path.unlink(missing_ok=True)
            return True, (f"Готово: {file}. Вставь в ответ [img:tmp/gen/{file.name}] или приложи "
                          "через send_file. Повторной генерации не было.")
        except GenError as exc:
            return False, redact(exc.text, key)
        except (OSError, NetError, HttpError, ValueError, KeyError):
            return False, "Не удалось проверить статус. Повторной генерации не было."

    def _generate(self, key: str, model: str, inp: dict, cfg: dict, charge: Charge) -> tuple[Path, str | None]:
        net = self.net(cfg)
        signature = hashlib.sha256(json.dumps([model, inp], sort_keys=True).encode()).hexdigest()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        # Separate processes and concurrent calls can otherwise both pass the pending check.
        lock = self.state_dir / ("submit-" + signature + ".lock")
        with lock.open("a") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise GenError("pending", "Этот кадр уже отправляется. Дождись результата.") from None
            try:
                return self._submit(key, model, inp, cfg, charge, net, signature)
            finally:
                lock.unlink(missing_ok=True)

    def _submit(self, key, model, inp, cfg, charge, net, signature):
        pending = self.state_dir / ("waiting-" + signature + ".json")
        for path, job in self._pending():
            if path == pending:
                raise GenError("pending", f"Задача уже принята. Используй image_gen_status(task_id={job['id']}).")
        # Persist before POST. Even a process exit before the response must not allow
        # an immediate duplicate. No prompt, key or image data in the marker.
        marker = self.state_dir / ("uncertain-" + signature + ".stamp")
        if left := self._cooldown(marker):
            raise GenError("uncertain", f"Оплата прошлого кадра неизвестна. Осталось {left} с паузы. "
                           "Не повторяй и не меняй описание для обхода паузы.")
        token = self.quota.reserve(cfg["per_hour"], cfg["per_day"])
        try:
            with marker.open("wb") as out:
                os.fchmod(out.fileno(), 0o600)
                now = self.clock()
                os.utime(out.fileno(), (now, now))
                os.fsync(out.fileno())
        except OSError:
            self.quota.release(token)
            raise GenError("state", "Не удалось записать состояние. Платный запрос не отправлен.") from None
        try:
            # async: true — сразу id задачи; без него POST держит соединение до конца рисования
            charge.submitted = True
            charge.rubles = None
            resp = self._api(net, "POST", "/media", key, {"model": model, "async": True, "input": inp},
                             timeout=CREATE_TIMEOUT_SEC)
        except HttpError as e:
            if 400 <= e.status < 500 and e.status != 408:
                marker.unlink(missing_ok=True)
                charge.submitted = False
                self.quota.release(token)          # задача не принята — денег не списали
            else:
                now = self.clock()
                os.utime(marker, (now, now))
            error = self._http_error(e, key, "запрос")
            if charge.submitted:
                error.text += " Оплата неизвестна. Пауза для этого кадра 4 минуты."
            raise error from None
        except NetError as e:
            now = self.clock()
            os.utime(marker, (now, now))
            raise GenError("net", f"нет связи с polza.ai ({redact(e, key)[:150]}); повторять сама "
                                  "не стала, чтобы не заплатить дважды. Оплата неизвестна. "
                                  "Пауза для этого кадра 4 минуты.") from None

        task_id = resp.get("id") or resp.get("taskId") or resp.get("requestId")
        if isinstance(task_id, int) and not isinstance(task_id, bool):
            task_id = str(task_id)
        if task_id is not None and not (isinstance(task_id, str) and _TASK_ID_RE.fullmatch(task_id)
                                        and task_id not in (".", "..")):
            raise GenError("bad_answer", "polza.ai вернула странный id задачи")
        deadline = self.monotonic() + cfg["poll_timeout_sec"]
        charge.waiting = charge.accepted_id = task_id
        if task_id:
            tmp = pending.with_suffix("." + secrets.token_hex(8))
            try:
                with open(tmp, "x") as out:
                    os.fchmod(out.fileno(), 0o600)
                    json.dump({"time": self.clock(), "id": task_id, "model": model}, out)
                os.replace(tmp, pending)
                if charge.on_accept:
                    charge.on_accept(task_id)
                marker.unlink(missing_ok=True)
            except OSError:
                tmp.unlink(missing_ok=True)
                # The provider accepted this job. Still try to deliver it.
        poll_errors = 0
        while True:
            observed_id = resp.get("id") or resp.get("taskId") or resp.get("requestId")
            if task_id is not None and observed_id is not None and str(observed_id) != task_id:
                raise GenError("bad_answer", "polza.ai вернула ответ для другой задачи")
            status = str(resp.get("status") or ("completed" if _find_image(resp) else "pending")).lower()
            if status in DONE or status in FAILED:
                charge.from_terminal(resp)
            if status in DONE:
                found = _find_image(resp)
                if not found:
                    charge.waiting = None
                    pending.unlink(missing_ok=True)
                    marker.unlink(missing_ok=True)
                    text = redact(json.dumps(resp, ensure_ascii=False), key)[:300]
                    raise GenError("no_image", f"polza.ai говорит «готово», но картинки в ответе нет. "
                                               f"Ответ: {text}. Сама не повторяла.")
                image = self._save(self._image_bytes(net, found, cfg))
                charge.waiting = None
                pending.unlink(missing_ok=True)
                marker.unlink(missing_ok=True)
                return image, task_id
            if status in FAILED:
                charge.waiting = None
                pending.unlink(missing_ok=True)
                marker.unlink(missing_ok=True)
                raise self._failed(resp, key)
            if not task_id:
                raise GenError("bad_answer", "в ответе polza.ai нет ни картинки, ни id задачи")
            left = deadline - self.monotonic()
            if left <= 0:
                raise GenError("timeout", f"не дождалась картинки за {cfg['poll_timeout_sec']} с "
                                          f"(задача {task_id}). Не повторяй оплату. Используй image_gen_status(task_id={task_id}).")
            self.sleep(min(POLL_EVERY_SEC, left))
            try:
                resp = self._api(net, "GET", "/media/" + urllib.parse.quote(task_id, safe=""), key, None,
                                 timeout=max(5.0, min(30.0, deadline - self.monotonic())))
                poll_errors = 0
            except HttpError as e:
                if 400 <= e.status < 500:
                    raise self._http_error(e, key, "опрос задачи") from None
                poll_errors += 1
                if poll_errors > MAX_POLL_ERRORS:
                    raise self._http_error(e, key, "опрос задачи") from None
                resp = {"status": "processing"}
            except NetError as e:
                poll_errors += 1
                if poll_errors > MAX_POLL_ERRORS:
                    raise GenError("net", f"пропала связь с polza.ai при опросе "
                                          f"({redact(e, key)[:150]})") from None
                resp = {"status": "processing"}
            except GenError:
                poll_errors += 1                      # кривой JSON в опросе — как сбой связи
                if poll_errors > MAX_POLL_ERRORS:
                    raise
                resp = {"status": "processing"}

    def _image_bytes(self, net, found: tuple, cfg: dict) -> bytes:
        kind, value = found
        if kind == "b64":
            try:
                data = base64.b64decode(value.split(",", 1)[-1], validate=False)
            except (binascii.Error, ValueError):
                raise GenError("bad_answer", "битый base64 в ответе polza.ai") from None
            if len(data) > MAX_IMAGE_BYTES:
                raise GenError("bad_answer", "картинка слишком большая")
            return data
        if not host_ok(value, cfg["image_hosts"]):
            raise GenError("bad_url", f"картинка лежит на запрещённом адресе ({_host_of(value)}); "
                                      f"разрешены только https и {', '.join(cfg['image_hosts'])}")
        try:
            # без Authorization: ключ уходит только в API
            return net.fetch("GET", value, headers={"User-Agent": UA}, body=None,
                             timeout=DOWNLOAD_TIMEOUT_SEC, max_bytes=MAX_IMAGE_BYTES,
                             allowed_hosts=tuple(cfg["image_hosts"]))
        except HttpError as e:
            raise GenError(f"http_{e.status}", f"не скачалась картинка: HTTP {e.status}") from None
        except NetError as e:
            raise GenError("net", f"не скачалась картинка: {str(e)[:150]}") from None

    def _save(self, data: bytes) -> Path:
        with self._save_lock:              # имя выбирается и занимается одним потоком
            return self._save_file(data)

    def _save_file(self, data: bytes) -> Path:
        ext = image_ext(data)
        self.gen_dir.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(self.clock()))
        for _ in range(20):
            path = self.gen_dir / f"{stamp}-{secrets.token_hex(2)}{ext}"
            if not path.exists() and not path.with_suffix(META_EXT).exists():
                break
        tmp = self.gen_dir / f".{path.name}.part"
        try:
            with open(tmp, "wb") as f:
                f.write(data)
            os.chmod(tmp, 0o644)
            os.replace(tmp, path)
        except OSError as e:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise GenError("save", f"не сохранилась картинка: {e.strerror}") from None
        return path
