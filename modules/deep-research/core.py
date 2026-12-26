"""Общее для deep-research: настройки, хранилище задач, проверка запроса, лимиты, журнал.

Задача — файл state/jobs/<id>.json. Все изменения идут под одной блокировкой
(state/jobs.lock, flock) и записываются атомарно (временный файл + rename), поэтому
tools.py, датчик и рабочий процесс не мешают друг другу.

Состояния задачи: queued → running → done | failed; queued/running → cancelled.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import secrets
import signal
import time
from datetime import datetime
from pathlib import Path

from page_cache import PageCache, url_key

MODULE = "deep-research"
MODULE_DIR = Path(__file__).resolve().parent
STATE_DIR = MODULE_DIR / "state"
CONFIG_FILE = MODULE_DIR / "config.json"
WORKER = MODULE_DIR / "worker.py"

JOB_VERSION = 1
QUERY_MAX = 300
NOTE_MAX = 200
ACTIVE = ("queued", "running")
FINISHED = ("done", "failed", "cancelled")
CONFIDENCES = ("высокая", "средняя", "низкая", "нет данных")

DEFAULTS = {
    "model": "opus",
    "model_fast": "haiku",   # 1.1.0: план поиска и запасной поиск — быстрая модель
    "backend": "",                     # 1.2.0: файл входа к моделям демона (без секретов); "" — подписка
    "pages_quick": 6,                   # сколько страниц читать в быстром и глубоком поиске
    "pages_deep": 10,
    "fetch_timeout_sec": 12,            # предел на одну страницу
    "daily_max": 3,
    "queue_max": 3,
    "timeout_deep_sec": 900,
    "timeout_quick_sec": 600,           # общий срок быстрого поиска (все шаги вместе)
    "timeout_edit_sec": 120,
    "link_check_timeout_sec": 10,
    "keep_days": 30,
    "proxy_http": "",
    "proxy_https": "",
    "searxng_url": "http://127.0.0.1:8888",
    "workdir": "/tmp/heather-research-claude",
}
_RANGES = {
    "daily_max": (-1, 50), "queue_max": (0, 10), "timeout_deep_sec": (60, 1800),
    "timeout_quick_sec": (30, 1200), "timeout_edit_sec": (30, 600),
    "link_check_timeout_sec": (2, 60), "keep_days": (1, 365),
    "pages_quick": (2, 12), "pages_deep": (3, 16), "fetch_timeout_sec": (4, 40),
}
_MODEL_RE = re.compile(r"^[a-z0-9][a-z0-9.\-]{2,60}(?:\[1m\])?$")   # [1m] — окно контекста 1 млн
_PROXY_RE = re.compile(r"^https?://[A-Za-z0-9.\-]+:\d{1,5}/?$")
_URL_RE = re.compile(r"^https?://[A-Za-z0-9.\-]+(:\d{1,5})?/?$")
ID_RE = re.compile(r"^r-\d{8}-\d{4}-[0-9a-f]{4}$")
REQUEST_RE = re.compile(r"^[0-9a-f]{32}$")
SOURCE_ROUTES = ("video_first", "docs_first", "blended")
VIDEO_QUERY_MAX = 120
SOURCE_URL_MAX = 512
BROWSER_MODES = ("auto", "off", "first")

ERROR_TEXT = {
    "api_5xx": "сбой на стороне API (5xx)",
    "api_429": "лимит запросов API (429)",
    "api_auth": "нет входа в Claude (401/403)",
    "api_overloaded": "API перегружен",
    "safeguards": "сработал защитный фильтр модели, повтор не поможет",
    "timeout": "не уложился во время",
    "search_down": "поиск в сети не дал ни одной страницы (ни SearXNG, ни запасной поиск)",
    "bad_json": "claude вернул не JSON",
    "format": "в ответе нет блока BRIEF",
    "no_claude": "программа claude не найдена",
    "config": "настройка входа к моделям неверна (файл входа не читается)",
    "interrupted": "рабочий процесс оборвался (перезапуск, выключение)",
    "unknown": "неизвестная ошибка",
}


class ResearchError(Exception):
    """Отказ с понятной причиной (для инструментов)."""

    def __init__(self, message: str, code: str = ""):
        super().__init__(message)
        self.code = code


# ====================================================================== настройки
def load_config(path: Path | None = None) -> dict:
    """config.json поверх значений по умолчанию. Неверное поле → значение по умолчанию,
    причина в cfg["problems"]. Испорченный файл → все значения по умолчанию."""
    path = path or CONFIG_FILE
    cfg = dict(DEFAULTS)
    problems: list[str] = []
    try:
        raw = json.loads(Path(path).read_text("utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("не объект")
    except FileNotFoundError:
        raw = {}
    except (OSError, ValueError) as e:
        raw = {}
        problems.append(f"config.json не читается ({type(e).__name__}) — взяты значения по умолчанию")
    for key, val in raw.items():
        if key not in DEFAULTS:
            continue
        ok = False
        if key in _RANGES:
            lo, hi = _RANGES[key]
            ok = isinstance(val, int) and not isinstance(val, bool) and lo <= val <= hi
        elif key in ("model", "model_fast"):
            ok = isinstance(val, str) and bool(_MODEL_RE.match(val))
        elif key == "backend":
            ok = isinstance(val, str) and (val == "" or (
                val.startswith("/") and val.endswith(".json") and ".." not in val.split("/")
                and len(val) > 6))
        elif key in ("proxy_http", "proxy_https"):
            ok = isinstance(val, str) and (val == "" or bool(_PROXY_RE.match(val)))
        elif key == "searxng_url":
            ok = isinstance(val, str) and bool(_URL_RE.match(val))
        elif key == "workdir":
            ok = (isinstance(val, str) and val.startswith("/tmp/") and ".." not in val.split("/")
                  and len(val) > 5)
        if ok:
            cfg[key] = val
        else:
            problems.append(f"{key}: неверное значение — взято {DEFAULTS[key]!r}")
    cfg["problems"] = problems
    return cfg


# ====================================================================== мелочи
def sanitize(s, limit: int = 0) -> str:
    """Одна строка без управляющих символов (для журналов, событий и ответов)."""
    s = re.sub(r"[\x00-\x1f\x7f  ]+", " ", str(s)).strip()
    s = re.sub(r"\s{2,}", " ", s)
    if limit and len(s) > limit:
        s = s[:limit - 1].rstrip() + "…"
    return s


def local_day(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d")


def fmt_time(ts: float | None) -> str:
    return datetime.fromtimestamp(ts).strftime("%d.%m %H:%M") if ts else "—"


def span(sec: float) -> str:
    sec = max(0, int(sec))
    if sec < 60:
        return f"{sec} с"
    if sec < 3600:
        return f"{sec // 60} мин {sec % 60} с"
    return f"{sec // 3600} ч {sec % 3600 // 60} мин"


def atomic_write(path: Path, data: str) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


# ====================================================================== проверка запроса
_PRIVATE = [
    (re.compile(r"\d{7,}"), "в запросе 7 и более цифр подряд (похоже на номер или сумму)"),
    (re.compile(r"\bдоговор(а|у|ом|е|ы|ов|ам|ами|ах)?\b", re.I), "слово «договор»"),
    (re.compile(r"\bномер\w*\s+(\w+\s+)?сч[её]т", re.I), "«номер счёта»"),
    (re.compile(r"\bпарол\w*", re.I), "слово «пароль»"),
    (re.compile(r"\bтокен\w*", re.I), "слово «токен»"),
    (re.compile(r"\bключ(а|у|ом|е|и|ей|ам|ами|ах)?\b", re.I), "слово «ключ»"),
    (re.compile(r"\b(password|passwd|token|api[\s_-]?key|secret)\b", re.I),
     "слово про пароль, токен или ключ"),
    (re.compile(r"[\w.+\-]+@[\w\-]+\.[\w.\-]+"), "адрес электронной почты"),
    (re.compile(r"(?<!\d)(?:\+?7|8)[\s\-(]*\d{3}[\s\-)]*\d{3}[\s\-]*\d{2}[\s\-]*\d{2}(?!\d)"),
     "номер телефона"),
    (re.compile(r"\+\d[\d\s\-()]{8,}\d"), "номер телефона"),
]


def check_query(query) -> str:
    """Чистый запрос или ResearchError с причиной. Лимит при отказе не списывается."""
    if not isinstance(query, str) or not query.strip():
        raise ResearchError("Пустой запрос: напиши, что искать (компания, тикер, тема).")
    q = sanitize(query)
    if len(q) > QUERY_MAX:
        raise ResearchError(f"Запрос длиннее {QUERY_MAX} знаков ({len(q)}): сократи его.")
    for rx, why in _PRIVATE:
        if rx.search(q):
            raise ResearchError(
                f"Отказ: {why}. В запрос идут только названия компаний, тикеры и темы, без сумм, "
                "ФИО, номеров, договоров и ключей. Лимит не списан.")
    return q


def check_source_route(route, video_queries) -> tuple[str, list[str]]:
    if route is None:
        route = ""
    if route not in ("", *SOURCE_ROUTES):
        raise ResearchError("Неизвестный маршрут источников.", "invalid_query")
    if video_queries is None:
        return route, []
    if not route or not isinstance(video_queries, list) or len(video_queries) > 2:
        raise ResearchError("Для явного маршрута допустимы до двух запросов YouTube.", "invalid_query")
    queries = {}
    for raw in video_queries:
        try:
            query = check_query(raw)
        except ResearchError as e:
            raise ResearchError(str(e), "invalid_query") from None
        if len(query) > VIDEO_QUERY_MAX:
            raise ResearchError("Запрос YouTube длиннее 120 знаков.", "invalid_query")
        queries.setdefault(query.casefold(), query)
    return route, list(queries.values())


def check_source_urls(values) -> list[str]:
    if values is None:
        return []
    if not isinstance(values, list) or len(values) > 2:
        raise ResearchError("Допустимо до двух публичных адресов источников.", "invalid_query")
    urls = []
    for value in values:
        address = url_key(value) if isinstance(value, str) and len(value) <= SOURCE_URL_MAX else None
        if not address:
            raise ResearchError("Адрес источника должен быть публичным HTTPS без закрытых данных.",
                                "invalid_query")
        if address not in urls:
            urls.append(address)
    return urls


# ====================================================================== хранилище
class Store:
    def __init__(self, state_dir: Path | None = None, clock=time.time):
        self.state = Path(state_dir or STATE_DIR)
        self.jobs = self.state / "jobs"
        self.clock = clock

    def ensure(self) -> None:
        self.jobs.mkdir(parents=True, exist_ok=True, mode=0o700)

    @contextlib.contextmanager
    def lock(self):
        self.ensure()
        fd = os.open(self.state / "jobs.lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def path(self, job_id: str) -> Path:
        if not isinstance(job_id, str) or not ID_RE.match(job_id):
            raise ResearchError(f"Неверный id «{sanitize(job_id, 40)}»: он выглядит как r-20261118-1543-ab12.")
        return self.jobs / f"{job_id}.json"

    @staticmethod
    def migrate(job: dict) -> dict:
        """Старые и неполные записи → текущий формат (новые поля со значениями по умолчанию)."""
        for k, v in (("depth", "deep"), ("note", ""), ("request_id", None), ("use_video", False),
                     ("study", False), ("source_route", ""), ("video_queries", []),
                     ("browser_mode", "off"), ("source_urls", []),
                     ("status", "failed"), ("created", 0.0), ("seq", 0),
                     ("started", None), ("finished", None), ("pid", None), ("child_pid", None),
                     ("mono_start", None), ("error_kind", None), ("error_detail", ""),
                     ("brief", ""), ("notes", ""), ("quotes", ""), ("confidence", None),
                     ("cost_usd", None), ("turns", None), ("links_alive", None),
                     ("links_dead", None), ("notified", False), ("cancel_requested", False)):
            job.setdefault(k, v)
        job["version"] = JOB_VERSION
        return job

    def read(self, job_id: str) -> dict | None:
        try:
            job = json.loads(self.path(job_id).read_text("utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            return None
        return self.migrate(job) if isinstance(job, dict) and job.get("id") == job_id else None

    def write(self, job: dict) -> None:
        self.ensure()
        atomic_write(self.path(job["id"]), json.dumps(job, ensure_ascii=False, indent=1))

    def all(self) -> list[dict]:
        try:
            names = sorted(os.listdir(self.jobs))
        except FileNotFoundError:
            return []
        out = []
        for n in names:
            if n.endswith(".json") and ID_RE.match(n[:-5]):
                j = self.read(n[:-5])
                if j:
                    out.append(j)
        out.sort(key=lambda j: (j["created"], j["seq"], j["id"]))
        return out

    def update(self, job_id: str, fn) -> dict | None:
        """fn(job) меняет задачу; вернул False — не записывать. Возвращает задачу или None."""
        with self.lock():
            job = self.read(job_id)
            if job is None:
                return None
            if fn(job) is False:
                return job
            self.write(job)
            return job

    # ------------------------------------------------------------------ счёт и лимиты
    @staticmethod
    def counts_today(job: dict) -> bool:
        """В суточный лимит идут все принятые запуски, кроме отменённых до начала работы."""
        return not (job["status"] == "cancelled" and not job["started"])

    def today_count(self, jobs: list[dict] | None = None, now: float | None = None,
                    *, study: bool = False) -> int:
        now = self.clock() if now is None else now
        day = local_day(now)
        jobs = self.all() if jobs is None else jobs
        return sum(1 for j in jobs if (j.get("study") is True) == study
                   and local_day(j["created"]) == day and self.counts_today(j))

    def new_id(self, now: float) -> str:
        stamp = datetime.fromtimestamp(now).strftime("%Y%m%d-%H%M")
        while True:
            jid = f"r-{stamp}-{secrets.token_hex(2)}"
            if not self.path(jid).exists():
                return jid

    def enqueue(self, query, depth: str = "deep", note: str = "", cfg: dict | None = None,
                *, request_id: str | None = None, use_video: bool = False, study: bool = False,
                source_route=None, video_queries=None, browser_mode=None, source_urls=None) -> dict:
        """Проверки и постановка в очередь. Отказ — ResearchError (лимит не списывается)."""
        cfg = cfg or load_config()
        try:
            q = check_query(query)
        except ResearchError as e:
            raise ResearchError(str(e), "invalid_query") from None
        source_route, video_queries = check_source_route(source_route, video_queries)
        source_urls = check_source_urls(source_urls)
        use_video = bool(use_video or source_route)
        if browser_mode is not None and browser_mode not in BROWSER_MODES:
            raise ResearchError("Неизвестный способ чтения страниц.", "invalid_query")
        if request_id is not None and (not isinstance(request_id, str)
                                       or not REQUEST_RE.fullmatch(request_id)):
            raise ResearchError("Неверный идентификатор запроса.")
        if study and request_id is None:
            raise ResearchError("Для поиска Study нужен идентификатор запроса.")
        if depth not in ("deep", "quick"):
            raise ResearchError("depth — «deep» (глубокий, до 10 минут) или «quick» (быстрый, обычно 1–3 минуты).")
        note = sanitize(note or "")
        if len(note) > NOTE_MAX:
            raise ResearchError(f"Заметка длиннее {NOTE_MAX} знаков.")
        with self.lock():
            now = self.clock()
            jobs = self.all()
            used = self.today_count(jobs, now, study=study)
            if request_id is not None:
                for old in jobs:
                    if old["request_id"] == request_id:
                        if (old["query"], old["depth"], old["note"], old["use_video"],
                            old["study"], old["source_route"], old["video_queries"],
                            old["source_urls"]) != (q, depth, note, use_video, study,
                                                    source_route, video_queries, source_urls):
                            raise ResearchError("Идентификатор уже связан с другим запросом.")
                        return {**old, "ahead": 0, "used": used, "reused": True}
            if not study and 0 <= cfg["daily_max"] <= used:
                raise ResearchError(
                    f"Суточный лимит исчерпан: сегодня уже {used} из {cfg['daily_max']}. Лимит "
                    "меняет только хозяин (config.json, daily_max); новые сутки — по местной дате.")
            queued = [j for j in jobs if j["status"] == "queued"]
            running = [j for j in jobs if j["status"] == "running"]
            if (running or queued) and len(queued) >= cfg["queue_max"]:
                busy = "одна задача идёт, " if running else ""
                raise ResearchError(
                    f"Очередь полна: {busy}в очереди {len(queued)} (не больше {cfg['queue_max']}). "
                    "Подожди или отмени ненужную (research_cancel). Лимит не списан.")
            seq = max((j["seq"] for j in jobs), default=0) + 1      # порядок очереди при равном времени
            job = self.migrate({"id": self.new_id(now), "query": q, "depth": depth, "note": note,
                                "request_id": request_id, "use_video": use_video, "study": study,
                                "source_route": source_route, "video_queries": video_queries,
                                "source_urls": source_urls,
                                "status": "queued", "created": now,
                                "seq": seq})
            self.write(job)
        job["ahead"] = len(running) + len(queued)
        job["used"] = used + 1
        return job

    def cleanup(self, keep_days: int, now: float | None = None) -> list[str]:
        """Удаляет завершённые задачи старше keep_days. Активные не трогает."""
        now = self.clock() if now is None else now
        gone = []
        with self.lock():
            for j in self.all():
                ref = j["finished"] or j["created"]
                if j["status"] in FINISHED and now - ref > keep_days * 86400:
                    with contextlib.suppress(OSError):
                        self.path(j["id"]).unlink()
                        gone.append(j["id"])
            # брошенные временные файлы атомарной записи (процесс убили посреди записи)
            for tmp in self.jobs.glob(".*.tmp"):
                with contextlib.suppress(OSError):
                    if now - tmp.stat().st_mtime > 3600:
                        tmp.unlink()
        PageCache(self.state, clock=lambda: now).prune()
        return gone

    # ------------------------------------------------------------------ журнал
    def journal(self, job_id: str, status: str, duration: float | None = None,
                error: str | None = None, now: float | None = None) -> str:
        """Журнал без текстов: только id, статус, длительность, тип ошибки."""
        now = self.clock() if now is None else now
        rec = {"ts": round(now, 1), "id": job_id, "status": status}
        if duration is not None:
            rec["sec"] = round(duration, 1)
        if error:
            rec["error"] = error
        self.ensure()
        line = json.dumps(rec, ensure_ascii=False)
        with open(self.state / "journal.log", "a", encoding="utf-8") as f:
            f.write(line + "\n")
        return line

    def prune_journal(self, keep_days: int, now: float | None = None) -> None:
        now = self.clock() if now is None else now
        p = self.state / "journal.log"
        try:
            lines = p.read_text("utf-8").splitlines()
        except OSError:
            return
        keep = []
        for ln in lines:
            try:
                if now - float(json.loads(ln)["ts"]) <= keep_days * 86400:
                    keep.append(ln)
            except (ValueError, KeyError, TypeError):
                continue
        if len(keep) != len(lines):
            with self.lock():
                atomic_write(p, "".join(x + "\n" for x in keep))


# ====================================================================== процессы
def proc_cmdline(pid) -> list[str]:
    try:
        raw = Path(f"/proc/{int(pid)}/cmdline").read_bytes()
    except (OSError, ValueError, TypeError):
        return []
    return [a.decode("utf-8", "replace") for a in raw.split(b"\0") if a]


def is_our_worker(pid, job_id: str, worker: Path = WORKER) -> bool:
    """pid — это именно наш worker.py для этой задачи (а не чужой процесс с тем же pid)."""
    args = proc_cmdline(pid)
    return any(a == str(worker) for a in args) and job_id in args


def is_claude_child(pid) -> bool:
    args = proc_cmdline(pid)
    return ("--no-session-persistence" in args
            and any(os.path.basename(a) == "claude" for a in args[:2]))


def group_alive(pgid: int, proc: str = "/proc") -> bool:
    """Есть ли в группе процессов кто-то, кроме зомби."""
    try:
        entries = os.listdir(proc)
    except OSError:
        return False
    for e in entries:
        if not e.isdigit():
            continue
        try:
            raw = Path(proc, e, "stat").read_text()
        except OSError:
            continue
        fields = raw[raw.rfind(")") + 2:].split()       # после имени: state ppid pgrp …
        if len(fields) > 2 and fields[2] == str(pgid) and fields[0] not in ("Z", "X"):
            return True
    return False


def kill_group(pid: int, grace: float = 5.0, proc=None) -> None:
    """SIGTERM группе процессов, через grace секунд — SIGKILL. proc — наш Popen лидера:
    его собираем (poll), чтобы не оставлять зомби."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(pid, sig)
        except (ProcessLookupError, PermissionError):
            break
        t_end = time.monotonic() + grace
        while time.monotonic() < t_end:
            if proc is not None:
                proc.poll()
            if not group_alive(pid):
                break
            time.sleep(0.1)
        else:
            continue
        break
    if proc is not None:
        proc.poll()


def stop_job_processes(job: dict, worker: Path = WORKER, grace: float = 5.0, proc=None) -> None:
    """Останавливает рабочий процесс задачи и его claude — только проверив cmdline."""
    pid, child = job.get("pid"), job.get("child_pid")
    if pid and is_our_worker(pid, job["id"], worker):
        try:
            if os.getpgid(pid) == pid:
                kill_group(pid, grace, proc)
        except OSError:
            pass
    if child and is_claude_child(child):
        try:
            if os.getpgid(child) == child:
                kill_group(child, 1.0)
        except OSError:
            pass


def cancel_job(store: Store, job_id: str, worker: Path = WORKER) -> dict:
    """Отмена задачи: из очереди — сразу; идущую — остановить процесс (pid проверен по cmdline)."""
    now = store.clock()
    with store.lock():
        job = store.read(job_id)
        if job is None:
            raise ResearchError(f"Задачи {job_id} нет (или она старше срока хранения).")
        if job["status"] not in ACTIVE:
            raise ResearchError(f"Задача {job_id} уже завершена ({job['status']}): отменять нечего.")
        was = job["status"]
        job.update({"status": "cancelled", "finished": now, "cancel_requested": True,
                    "notified": True})
        store.write(job)
    if was == "running":
        stop_job_processes(job, worker)
    store.journal(job_id, "cancelled", (now - job["started"]) if job["started"] else None, now=now)
    job["was"] = was
    return job
