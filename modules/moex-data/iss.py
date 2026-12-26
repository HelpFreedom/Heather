"""Клиент открытого ISS API Мосбиржи: настройки, ограничение частоты, кэш, журнал, ошибки.

Только чтение: GET-запросы к iss.moex.com без ключей и входа. Прокси по умолчанию нет
(переменные окружения http_proxy/https_proxy намеренно не используются); задать прокси
можно в config.json. Для официального HTTPS ISS используется отдельный корень НУЦ.
Таймаут 15 с, один повтор при 5xx и таймауте, при 4xx повторов нет.
Не чаще 2 запросов в секунду и не больше 120 в минуту. Кэш — в памяти и в state/cache.
Журнал state/iss.log: время, логическое имя метода, код ответа, длительность — без адресов,
тикеров и текстов ответов.
"""

from __future__ import annotations

import collections
import fcntl
import hashlib
import http.client
import json
import os
import re
import socket
import ssl
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

MODULE = "moex-data"
VERSION = "1.0.0"
MODULE_DIR = Path(__file__).resolve().parent
STATE_DIR = MODULE_DIR / "state"
CONFIG_FILE = MODULE_DIR / "config.json"
ISS_ROOT_FILE = MODULE_DIR / "moex-root.pem"
ISS_ROOT_SHA256 = "d26d2d0231b7c39f92cc738512ba54103519e4405d68b5bd703e9788ca8ecf31"

USER_AGENT = f"{MODULE}/{VERSION} (Heather home assistant; read-only)"
MSK = timezone(timedelta(hours=3))          # Москва — UTC+3 без перехода на летнее время
SOURCE = "ISS Мосбиржи (iss.moex.com)"

TTL_PRICE = 5 * 60                          # цены и торговые данные
TTL_REF = 12 * 3600                         # дивиденды, справочные данные, прошлые свечи
MIN_INTERVAL = 0.5                          # не чаще 2 запросов в секунду
PER_MINUTE = 120                            # и не больше 120 в минуту
MAX_WAIT = 60.0                             # дольше ждать очереди не будем — честная ошибка
DOWN_SEC = 60                               # после «недоступен» минуту не стучимся зря
MAX_BODY = 8 * 1024 * 1024
CACHE_KEEP_SEC = 2 * 86400                  # файлы кэша старше двух суток удаляются
CACHE_VERSION = 1
LOG_MAX = 256 * 1024

SECID_RE = re.compile(r"^[A-Z0-9][A-Z0-9._\-]{0,15}$")
_BASE_RE = re.compile(r"^https?://[A-Za-z0-9.\-]+(:\d{1,5})?(/[A-Za-z0-9._\-/]*)?$")
_PROXY_RE = re.compile(r"^https?://[A-Za-z0-9.\-]+:\d{1,5}/?$")
_METHOD_RE = re.compile(r"^[a-z_]{1,24}$")

DEFAULT_TICKERS = []
TICKERS_MAX = 40
DEFAULTS = {
    "iss_base": "https://iss.moex.com/iss",
    "proxy": "",
    "timeout_sec": 15,
    "tickers": DEFAULT_TICKERS,
}


# ====================================================================== ошибки
class IssError(Exception):
    """Отказ с понятной причиной. kind: unavailable, tls, timeout, http, unexpected, rate, input,
    unknown_secid."""

    def __init__(self, kind: str, text: str, method: str = "", code=None):
        super().__init__(text)
        self.kind = kind
        self.method = method
        self.code = code


class IssUnexpected(IssError):
    """ISS ответил не в том формате, который знает модуль. Данные не додумываются."""

    def __init__(self, method: str, code, detail: str):
        super().__init__(
            "unexpected",
            f"ISS ответил неожиданно: метод {method}, код {code if code is not None else '—'} — "
            f"{detail}. Данные не выдумываю; если так будет и дальше, модуль нужно поправить "
            "под новый формат ISS.",
            method, code)
        self.detail = detail


def _official_iss_url(url: str) -> bool:
    """Граница доверия сертификату модуля и HTTPS-перенаправлениям ISS."""
    try:
        target = urllib.parse.urlsplit(url)
        path = urllib.parse.unquote(target.path)
        return (target.scheme == "https" and target.hostname == "iss.moex.com"
                and target.port in (None, 443) and target.username is None and target.password is None
                and (target.path == "/iss" or target.path.startswith("/iss/"))
                and "\\" not in path and not {".", ".."}.intersection(path.split("/")))
    except ValueError:
        return False


class _IssRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _official_iss_url(newurl):
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _iss_ssl_context() -> ssl.SSLContext:
    """Загрузить ровно один проверенный корень в отдельный TLS-контекст."""
    try:
        der = ssl.PEM_cert_to_DER_cert(ISS_ROOT_FILE.read_text("ascii").strip())
    except (OSError, ValueError) as e:
        raise IssError("tls", "Не удалось прочитать корневой сертификат ISS из комплекта модуля.") from e
    if hashlib.sha256(der).hexdigest() != ISS_ROOT_SHA256:
        raise IssError("tls", "Отпечаток корневого сертификата ISS не совпал с ожидаемым.")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.verify_flags |= ssl.VERIFY_X509_STRICT
    context.load_verify_locations(cadata=ssl.DER_cert_to_PEM_cert(der))
    return context


# ====================================================================== настройки
def valid_secid(s) -> bool:
    return isinstance(s, str) and bool(SECID_RE.match(s))


def load_config(path: Path | None = None) -> dict:
    """config.json поверх значений по умолчанию. Неверное поле → значение по умолчанию,
    причина в cfg["problems"] (без самих значений). Испорченный файл → всё по умолчанию.
    Лишние ключи игнорируются: модуль не хранит ни количеств, ни сумм."""
    path = Path(path or CONFIG_FILE)
    cfg = {k: (list(v) if isinstance(v, list) else v) for k, v in DEFAULTS.items()}
    problems: list[str] = []
    try:
        raw = json.loads(path.read_text("utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("не объект")
    except FileNotFoundError:
        raw = {}
    except (OSError, ValueError) as e:
        raw = {}
        problems.append(f"config.json не читается ({type(e).__name__}) — взяты значения по умолчанию")
    for key, val in raw.items():
        if key not in DEFAULTS:
            problems.append(f"{sanitize(key, 40)}: неизвестный ключ — пропущен")
            continue
        if key == "iss_base":
            if isinstance(val, str) and _BASE_RE.match(val):
                cfg[key] = val.rstrip("/")
            else:
                problems.append("iss_base: неверный адрес — взят адрес по умолчанию")
        elif key == "proxy":
            if isinstance(val, str) and (val == "" or _PROXY_RE.match(val)):
                cfg[key] = val
            else:
                problems.append("proxy: неверное значение — работаю без прокси")
        elif key == "timeout_sec":
            if isinstance(val, int) and not isinstance(val, bool) and 3 <= val <= 60:
                cfg[key] = val
            else:
                problems.append("timeout_sec: нужно целое 3–60 — взято 15")
        elif key == "tickers":
            if not isinstance(val, list):
                problems.append("tickers: нужен список тикеров — взят список по умолчанию")
                continue
            out, bad = [], 0
            for t in val:
                if isinstance(t, str) and valid_secid(t.strip().upper()):
                    t = t.strip().upper()
                    if t not in out:
                        out.append(t)
                else:
                    bad += 1          # числа, объекты с количествами и т. п. — не берём
            if bad:
                problems.append(f"tickers: пропущено {bad} элемент(ов) — в списке только тикеры "
                                "строками, без количеств и сумм")
            if len(out) > TICKERS_MAX:
                problems.append(f"tickers: больше {TICKERS_MAX} — взяты первые {TICKERS_MAX}")
                out = out[:TICKERS_MAX]
            cfg[key] = out
    cfg["problems"] = problems
    return cfg


# ====================================================================== мелочи
def sanitize(s, limit: int = 0) -> str:
    """Одна строка без управляющих символов (для ответов и журнала)."""
    s = re.sub(r"[\x00-\x1f\x7f  ]+", " ", str(s)).strip()
    s = re.sub(r"\s{2,}", " ", s)
    if limit and len(s) > limit:
        s = s[:limit - 1].rstrip() + "…"
    return s


def msk_now(ts: float) -> datetime:
    return datetime.fromtimestamp(ts, MSK)


def msk_today(ts: float) -> date:
    return msk_now(ts).date()


def age_text(sec: float) -> str:
    sec = max(0, int(sec))
    if sec < 60:
        return f"{sec} с"
    if sec < 3600:
        return f"{sec // 60} мин"
    if sec < 86400:
        return f"{sec // 3600} ч {sec % 3600 // 60} мин"
    return f"{sec // 86400} дн"


# ====================================================================== частота
class RateLimiter:
    """Не чаще одного запроса в min_interval и не больше per_minute за 60 с.
    Ждёт сам (sleep); если ждать дольше max_wait — IssError(rate)."""

    def __init__(self, clock=time.monotonic, sleep=time.sleep, min_interval: float = MIN_INTERVAL,
                 per_minute: int = PER_MINUTE, max_wait: float = MAX_WAIT, path: Path | None = None):
        """path — общий файл отметок (state/rate.json под flock): тогда лимит общий для всех
        процессов модуля. clock для общего файла — time.monotonic (общие для системы часы)."""
        self.clock = clock
        self.sleep = sleep
        self.min_interval = min_interval
        self.per_minute = per_minute
        self.max_wait = max_wait
        self.path = Path(path) if path else None
        self.stamps: collections.deque[float] = collections.deque()

    def _wait_needed(self, stamps: collections.deque, now: float) -> float:
        while stamps and now - stamps[0] >= 60.0:
            stamps.popleft()
        wait = 0.0
        if stamps:
            wait = max(wait, stamps[-1] + self.min_interval - now)
        if self.per_minute and len(stamps) >= self.per_minute:
            wait = max(wait, stamps[0] + 60.0 - now)
        return wait

    def _try(self) -> float:
        """Одна попытка занять место: 0 — заняли, иначе сколько ждать."""
        if self.path is None:
            now = self.clock()
            wait = self._wait_needed(self.stamps, now)
            if wait <= 0:
                self.stamps.append(now)
            return wait
        try:
            fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        except OSError:
            self.path = None                      # нет доступа к state/ — хотя бы в своём процессе
            return self._try()
        with os.fdopen(fd, "r+", encoding="utf-8") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            now = self.clock()
            try:
                raw = json.loads(f.read() or "[]")
                vals = sorted(float(x) for x in raw if isinstance(x, (int, float))
                              and not isinstance(x, bool) and now - 60.0 < x <= now + 0.001)
            except (ValueError, TypeError):
                vals = []                             # битый файл или отметки до перезагрузки
            stamps = collections.deque(vals)
            wait = self._wait_needed(stamps, now)
            if wait <= 0:
                stamps.append(now)
                f.seek(0)
                f.truncate()
                json.dump(list(stamps)[-max(self.per_minute, 1) - 5:], f)
                f.flush()
            return wait                               # блокировка снимается при закрытии

    def acquire(self) -> None:
        waited = 0.0
        while True:
            wait = self._try()
            if wait <= 0:
                return
            if waited + wait > self.max_wait:
                raise IssError("rate", f"Слишком много запросов к ISS за минуту (лимит {self.per_minute}); "
                                       f"попробуй через {int(wait) + 1} с.")
            self.sleep(wait)
            waited += wait


# ====================================================================== кэш
class Cache:
    """Кэш ответов ISS по адресу: в памяти и в state/cache/<хэш>.json (атомарная запись)."""

    def __init__(self, directory: Path, clock=time.time):
        self.dir = Path(directory)
        self.clock = clock
        self.mem: dict[str, tuple[float, object]] = {}
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass

    def _file(self, key: str) -> Path:
        return self.dir / (hashlib.sha256(key.encode()).hexdigest()[:40] + ".json")

    def get(self, key: str, ttl: float):
        """(данные, время записи) или None, если нет или просрочено."""
        now = self.clock()
        hit = self.mem.get(key)
        if hit is None:
            try:
                raw = json.loads(self._file(key).read_text("utf-8"))
                if (isinstance(raw, dict) and raw.get("v") == CACHE_VERSION and raw.get("key") == key
                        and isinstance(raw.get("ts"), (int, float))):
                    hit = (float(raw["ts"]), raw.get("data"))
                    self.mem[key] = hit
            except (OSError, ValueError):
                hit = None
        if hit is None:
            return None
        ts, data = hit
        if ts > now + 60 or now - ts > ttl:       # из будущего (часы сбились) или просрочено
            return None
        return data, ts

    def put(self, key: str, data) -> None:
        ts = self.clock()
        self.mem[key] = (ts, data)
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=self.dir)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump({"v": CACHE_VERSION, "key": key, "ts": ts, "data": data}, f,
                              ensure_ascii=False)
                os.replace(tmp, self._file(key))
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
        except OSError:
            pass                                   # кэш на диске — не обязателен

    def prune(self, keep_sec: float = CACHE_KEEP_SEC) -> int:
        now = time.time()
        n = 0
        try:
            for p in self.dir.iterdir():
                if not p.is_file():
                    continue
                if p.suffix == ".json" or p.name.startswith(".tmp-"):
                    try:
                        if now - p.stat().st_mtime > keep_sec:
                            p.unlink()
                            n += 1
                    except OSError:
                        pass
        except OSError:
            pass
        return n

    def stats(self) -> dict:
        now = self.clock()
        stamps: dict[str, float] = {}
        try:
            for p in self.dir.glob("*.json"):
                try:
                    raw = json.loads(p.read_text("utf-8"))
                    if (isinstance(raw, dict) and isinstance(raw.get("ts"), (int, float))
                            and isinstance(raw.get("key"), str)):
                        stamps[raw["key"]] = float(raw["ts"])
                except (OSError, ValueError):
                    pass
        except OSError:
            pass
        for key, (ts, _) in self.mem.items():
            stamps[key] = max(ts, stamps.get(key, ts))
        if not stamps:
            return {"count": 0}
        vals = stamps.values()
        return {"count": len(stamps), "newest_age": now - max(vals), "oldest_age": now - min(vals)}


# ====================================================================== ответ
class Resp:
    __slots__ = ("method", "code", "data", "ts", "cached")

    def __init__(self, method: str, code, data: dict, ts: float, cached: bool):
        self.method = method
        self.code = code
        self.data = data
        self.ts = ts
        self.cached = cached


# ====================================================================== клиент
class Iss:
    def __init__(self, cfg: dict | None = None, state_dir: Path | None = None, clock=time.time,
                 mono=time.monotonic, sleep=time.sleep, limiter: RateLimiter | None = None):
        self.cfg = cfg if cfg is not None else load_config()
        self.state = Path(state_dir or STATE_DIR)
        self.clock = clock
        self.mono = mono
        try:
            self.state.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        self.cache = Cache(self.state / "cache", clock=clock)
        self.cache.prune()
        self.limiter = limiter or RateLimiter(clock=mono, sleep=sleep,
                                              path=self.state / "rate.json")
        proxy = self.cfg.get("proxy") or ""
        # Пустой ProxyHandler — запросы напрямую, даже если в окружении задан http(s)_proxy.
        self._proxies = {"http": proxy, "https": proxy} if proxy else {}
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler(self._proxies))
        self._iss_opener: urllib.request.OpenerDirector | None = None
        self.down_until = 0.0
        self.last_ok: float | None = None
        self.last_error: str | None = None
        self.requests = 0

    # -------------------------------------------------------------- адрес
    def url(self, path: str, params: dict | None = None) -> str:
        q = {"iss.meta": "off"}
        for k, v in (params or {}).items():
            if v is not None:
                q[k] = str(v)
        path = "/" + path.lstrip("/")
        return self.cfg["iss_base"] + urllib.parse.quote(path, safe="/._-") + "?" + \
            urllib.parse.urlencode(sorted(q.items()))

    # -------------------------------------------------------------- журнал
    def _log(self, method: str, code, started: float, attempt: int) -> None:
        if not _METHOD_RE.match(method):
            method = "other"
        code = code if isinstance(code, int) else sanitize(code, 20)
        line = (f"{msk_now(self.clock()).strftime('%Y-%m-%d %H:%M:%S')} {method} {code} "
                f"{int((self.mono() - started) * 1000)}ms try{attempt}\n")
        log = self.state / "iss.log"
        try:
            if log.exists() and log.stat().st_size > LOG_MAX:
                os.replace(log, self.state / "iss.log.1")
            with open(log, "a", encoding="utf-8") as f:
                f.write(line)
        except OSError:
            pass

    # -------------------------------------------------------------- запрос
    def get(self, method: str, path: str, params: dict | None = None, ttl: float = TTL_PRICE,
            use_cache: bool = True, force: bool = False,
            validate: Callable[[Resp], object] | None = None) -> Resp:
        """GET с кэшем. Если передана проверка, сохраняются только пригодные ответы."""
        url = self.url(path, params)
        if use_cache:
            hit = self.cache.get(url, ttl)
            if hit is not None:
                data, ts = hit
                if isinstance(data, dict):
                    cached = Resp(method, 200, data, ts, True)
                    try:
                        if validate is not None:
                            validate(cached)
                    except IssUnexpected:
                        pass  # сохранённый старой версией ответ — запрашиваем заново
                    else:
                        return cached
        code, data = self._fetch(method, url, force)
        resp = Resp(method, code, data, self.clock(), False)
        if validate is not None:
            try:
                validate(resp)
            except IssUnexpected as e:
                self.last_error = f"{method}: {e.detail}"
                raise
        self.cache.put(url, data)
        return resp

    def _down(self, text: str) -> None:
        self.down_until = self.mono() + DOWN_SEC
        self.last_error = text

    def _opener_for(self, url: str) -> urllib.request.OpenerDirector:
        if not _official_iss_url(url):
            return self.opener
        if self._iss_opener is None:
            self._iss_opener = urllib.request.build_opener(
                urllib.request.ProxyHandler(self._proxies),
                urllib.request.HTTPSHandler(context=_iss_ssl_context()),
                _IssRedirect(),
            )
        return self._iss_opener

    def _fetch(self, method: str, url: str, force: bool = False):
        if not force and self.mono() < self.down_until:
            raise IssError("unavailable",
                           "ISS Мосбиржи сейчас недоступен (минуту назад не ответил); "
                           f"следующая попытка через {int(self.down_until - self.mono()) + 1} с.", method)
        try:
            opener = self._opener_for(url)
        except IssError as e:
            self._down(f"{method}: {e}")
            self._log(method, "tls", self.mono(), 1)
            raise
        timeout = self.cfg.get("timeout_sec", 15)
        for attempt in (1, 2):
            self.limiter.acquire()
            started = self.mono()
            self.requests += 1
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT,
                                                       "Accept": "application/json"})
            try:
                with opener.open(req, timeout=timeout) as r:
                    code = r.status
                    body = r.read(MAX_BODY + 1)
            except urllib.error.HTTPError as e:
                code = e.code
                e.close()
                self._log(method, code, started, attempt)
                if 500 <= code <= 599:
                    if attempt == 1:
                        continue
                    self.last_error = f"{method}: HTTP {code}"
                    raise IssError("http", f"ISS ответил ошибкой сервера {code} (метод {method}), "
                                           "повтор тоже не удался. Попробуй позже.", method, code)
                self.last_error = f"{method}: HTTP {code}"
                raise IssError("http", f"ISS отказал: код {code}, метод {method}.", method, code)
            except (TimeoutError, socket.timeout) as e:  # noqa: B014 — для ясности
                self._log(method, "timeout", started, attempt)
                if attempt == 1:
                    continue
                self._down(f"{method}: таймаут")
                raise IssError("timeout", f"ISS не ответил за {timeout} с (метод {method}), "
                                          "повтор тоже. Попробуй позже.", method) from e
            except (urllib.error.URLError, ssl.SSLCertVerificationError) as e:
                reason = e.reason if isinstance(e, urllib.error.URLError) else e
                if isinstance(reason, ssl.SSLCertVerificationError):
                    self._log(method, "tls", started, attempt)
                    self._down(f"{method}: не прошла проверка сертификата TLS")
                    raise IssError("tls", f"Не удалось проверить сертификат TLS ISS (метод {method}).",
                                   method) from e
                if isinstance(reason, (TimeoutError, socket.timeout)):
                    self._log(method, "timeout", started, attempt)
                    if attempt == 1:
                        continue
                    self._down(f"{method}: таймаут")
                    raise IssError("timeout", f"ISS не ответил за {timeout} с (метод {method}), "
                                              "повтор тоже. Попробуй позже.", method) from e
                self._log(method, "neterr", started, attempt)
                self._down(f"{method}: нет соединения ({type(reason).__name__})")
                raise IssError("unavailable", "ISS Мосбиржи недоступен: нет соединения "
                                              f"({type(reason).__name__}). Сеть или сайт биржи.",
                               method) from e
            except (http.client.HTTPException, OSError) as e:
                self._log(method, "neterr", started, attempt)
                self._down(f"{method}: обрыв ({type(e).__name__})")
                raise IssError("unavailable", f"ISS Мосбиржи недоступен: обрыв соединения "
                                              f"({type(e).__name__}).", method) from e
            self._log(method, code, started, attempt)
            if len(body) > MAX_BODY:
                raise IssUnexpected(method, code, "ответ слишком большой")
            try:
                data = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                self.last_error = f"{method}: не JSON"
                raise IssUnexpected(method, code, "пришёл не JSON (например, страница «только для "
                                                  "подписчиков»)") from None
            if not isinstance(data, dict):
                raise IssUnexpected(method, code, "JSON не объект")
            self.down_until = 0.0
            self.last_ok = self.clock()
            return code, data
        raise AssertionError("недостижимо")  # pragma: no cover
