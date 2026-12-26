"""Авторежим: она сама ведёт дело по шагам, а программа будит её на следующий шаг.

В обычном разговоре её ход кончается репликой: дальше она не идёт без его слова или таймера.
Для дела из нескольких шагов (исследование, разбор материалов, сценарий, код в её папке)
нужна рабочая петля. Хозяин включает авторежим кнопкой в чате и
пишет в чат, что сделать. Дальше:

  1. когда её ход кончается, программа ставит следующий шаг через 30 секунд;
  2. в срок она просыпается в своей же сессии (помнит разговор) с пометкой «авторежим — это
     ты сама»: делает один шаг и заканчивает его вызовом finish_wake — message показывается
     хозяину как мини-лог (что сделала, что нашла, что дальше), next_step — что будет делать
     дальше, done: true — дело закончено;
  3. каждый её инструмент по ходу шага идёт в чат строкой журнала (сначала действие, потом
     отметка «готово» или «ошибка») — хозяин видит, что она делает, по мере того;
  4. done закрывает дело. Дальше — очередь владельца или заказанное им самообучение.
     Когда дел нет, таймер шагов выключен до нового поручения.

Остановка: та же кнопка или слово «стоп» в чате.
После нескольких неудач программа ставит поручение на паузу.
По достижении предела серии она берёт паузу и продолжает авторежим.

Паузы (новых шагов нет, авторежим остаётся включённым): запись экрана, заблокированный
экран, тихие часы, компьютер только что проснулся, предел шагов в час; после его сообщения в
чат — несколько минут от его последней реплики. Его сообщение посреди шага обрывает шаг:
разговор с ним важнее, недоделанное она продолжит со следующего шага.

Мини-лог — не «реплика первой»: в дневной лимит не идёт, без пузыря, звука и голоса.
Кнопка «Разрешить» остаётся как была; в настройках («Авторежим») её можно для авторежима
отключить — тогда опасные вызовы разрешаются сами и пишутся в журнал действий.

Решения пишутся в state/autorun.jsonl (heather-ctl auto). Обычный авторежим живёт в памяти
демона. Самообучение, явно запущенное по теме из чата, восстанавливается после перезапуска.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import re
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from . import config, prompts
from .jobflow import JobFlow
from . import reminders, session_activity, worklog
from .followup import in_quiet_hours as _in_quiet_hours


def in_quiet_hours(start: str, end: str, now: float) -> bool:
    """Тихие часы по часам петли (в тестах время управляемое)."""
    return _in_quiet_hours(start, end, datetime.fromtimestamp(now))

log = logging.getLogger("heather.autorun")

SOURCE = "auto"                       # source её шагов и сообщений-мини-логов
JOURNAL = config.STATE / "autorun.jsonl"
JOURNAL_KEEP = 2000                   # строк в журнале (старые обрезаются)
PLANS = config.MEMORY / "cold" / "plans.md"

STEP_INTERVAL = 30                   # пауза между шагами вне явно обозначенных ограничений
RECHECK_SEC = 60                      # во время паузы проверять так часто
BUSY_RECHECK_SEC = 1                  # ждём завершения интерактивного хода локально
RESUME_SEC = 45                       # после пробуждения компьютера сеть ещё поднимается
TASK_FRESH_SEC = 3 * 3600             # его сообщение не старше — это и есть дело
TASK_MAX = 2000
NEXT_MAX = 600
ACTIONS_KEEP = 400                    # строк журнала действий в памяти (и в окне после загрузки)
STALLS_MAX = 2
RECOVERY_SEC = 15 * 60
BATCH_PAUSE_SEC = 10 * 60
STOP_WORDS = {"стоп", "stop"}
STUDY_REQUESTED = "autorun_owner_study"
STUDY_START = re.compile(
    r"(?:(?:приступай|приступи)\s+к\s+самообучению|"
    r"(?:начни|запусти|включи|продолжи)\s+(?:самообучение|(?:новый\s+)?цикл\s+самообучения))"
    r"(?:\s+по\s+теме\s*:?[ \t]*|[,.]?\s*цель\s*[:—–-]\s*|\s*[:—–-]\s*)(?P<topic>\S[^\r\n]{0,399})",
    re.IGNORECASE)
STUDY_PRIVATE_BUDGET = re.compile(
    r"[.;,]\s*(?:мой\s+)?бюджет\s*[:—–-]?\s*(?=[\d₽$€])", re.IGNORECASE)
STUDY_STOP = re.compile(r"(?:останови|выключи|заверши|прекрати) (самообучение|авторежим)[.!]?",
                        re.IGNORECASE)
STUDY_PHASE_LABELS = {
    "steering": "учитываю реплику",
    "planning": "выбираю вопрос", "plan_retry": "подбираю другой шаг",
    "queued_question": "вопрос выбран", "searching": "жду источники",
    "reviewing": "разбираю результат", "measuring": "проверяю на примере",
    "browsing": "работаю в Firefox", "visual": "разбираю снимок",
    "waiting": "ожидаю", "completed": "итог записан",
}
WAITING_FOR_JOB = "Жду твоего поручения"
FIREFOX_TOOL = "mcp__heather__firefox"
FIREFOX_READS = ("search", "read", "follow", "search_site")
HIDDEN = {"finish_wake", "permission", "suspend_after_reply"}   # служебные — в журнал не пишем
_ARG_KEY = {"Bash": "command", "Read": "file_path", "Glob": "pattern", "Grep": "pattern",
            "WebSearch": "query", "WebFetch": "url"}


# ------------------------------------------------------------------------------ текст
def words(text: str) -> list[str]:
    return re.findall(r"[a-zа-яё0-9]+", str(text or "").lower())


def is_stop(text: str) -> bool:
    """Первое слово его реплики — «стоп»: авторежим выключается (дальше в тексте может быть
    новое указание — оно дойдёт до неё обычной репликой)."""
    w = words(text)
    return bool(w) and w[0] in STOP_WORDS


def is_pure_stop(text: str) -> bool:
    """Реплика состоит из одних «стоп»: будить её не нужно."""
    w = words(text)
    return bool(w) and all(x in STOP_WORDS for x in w)


def study_topic(text: str) -> str:
    match = STUDY_START.fullmatch(text.strip())
    if not match or len(text.strip().splitlines()) != 1:
        return ""
    topic = STUDY_PRIVATE_BUDGET.split(match["topic"], maxsplit=1)[0]
    topic = topic.rstrip(".! ").strip('«»"“” ').strip()
    if not words(topic) or topic.startswith((':', '>', '`', 'по теме ')):
        return ""
    return topic


def _one(text, limit: int = 220) -> str:
    s = " ".join(str(text or "").split())
    return s if len(s) <= limit else s[:limit - 1] + "…"


def _short_path(p) -> str:
    home = str(config.HOME) + "/"
    s = str(p or "")
    return s.replace(home, "") or "…"


def _args_text(args: dict, limit: int = 140) -> str:
    parts = []
    for k, v in list(args.items())[:5]:
        if isinstance(v, (dict, list)):
            v = json.dumps(v, ensure_ascii=False)
        elif isinstance(v, str):
            v = _one(v, 70)
        parts.append(f"{k}={v}")
    return _one(", ".join(parts), limit)


def action_text(name: str, args: dict) -> str:
    """Одна строка журнала: что она делает. "" — служебный вызов, в журнал не идёт."""
    short = name.replace("mcp__heather__", "")
    if short in HIDDEN:
        return ""
    args = args if isinstance(args, dict) else {}
    if short == "Bash":
        return "$ " + _one(args.get("command"), 260)
    if short == "Read":
        return "читает " + _short_path(args.get("file_path"))
    if short == "Write":
        return "создаёт " + _short_path(args.get("file_path"))
    if short in ("Edit", "MultiEdit", "NotebookEdit"):
        return "правит " + _short_path(args.get("file_path") or args.get("notebook_path"))
    if short == "Glob":
        return "ищет файлы: " + _one(args.get("pattern"))
    if short == "Grep":
        return "ищет в файлах: " + _one(args.get("pattern"))
    if short == "WebSearch":
        return "ищет в сети: " + _one(args.get("query"))
    if short == "WebFetch":
        return "открывает страницу: " + _one(args.get("url"))
    if short == "firefox":
        action = args.get("action")
        if action == "search":
            return "ищет в видимом Firefox: " + _one(args.get("query"))
        if action == "work_account":
            return "проверяет рабочий аккаунт через Firefox · " + _one(args.get("step"))
        return "Firefox · " + _one(action)
    if short == "private_material":
        return "локальное хранилище ключей · " + _one(args.get("action"))
    m = re.fullmatch(r"mcp__mod_([a-z0-9_]+)__(.+)", name)
    if m:
        module = m.group(1).replace("_", "-")
        return _one(f"{module}: {m.group(2)} {_args_text(args)}".rstrip(), 240)
    m = re.fullmatch(r"mcp__heather__(.+)", name)
    if m:
        return _one(f"{m.group(1)} {_args_text(args)}".rstrip(), 200)
    return _one(f"{name} {_args_text(args)}".rstrip(), 200)


def fingerprint(name: str, args: dict) -> tuple[str, str]:
    """Чем этот вызов отличается от других: инструмент и его главное (команда, файл, запрос;
    для правки — ещё и что именно правится). Два шага с одинаковым набором — «то же самое»."""
    args = args if isinstance(args, dict) else {}
    key = _ARG_KEY.get(name)
    if key:
        val = str(args.get(key) or "")[:300]
    elif name in ("Edit", "MultiEdit"):
        body = args.get("new_string") if name == "Edit" else args.get("edits")
        val = str(args.get("file_path") or "")[:200] + " " + hashlib.sha1(
            json.dumps(body, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:10]
    elif name == "Write":
        val = str(args.get("file_path") or "")[:200] + " " + hashlib.sha1(
            str(args.get("content") or "").encode()).hexdigest()[:10]
    else:
        val = json.dumps(args, ensure_ascii=False, sort_keys=True, default=str)[:300]
    return name, val


def heavy_running(proc: str = "/proc") -> str:
    """На компьютере идёт рендер или конвертация (ffmpeg). Не остановка — подсказка ей ничего
    тяжёлого рядом не запускать."""
    found = 0
    try:
        entries = os.listdir(proc)
    except OSError:
        return ""
    for e in entries:
        if e.isdigit():
            try:
                with open(os.path.join(proc, e, "comm"), "rb") as f:
                    comm = f.read(32).decode("utf-8", "replace").strip()
            except OSError:
                continue
            if comm.startswith("ffmpeg"):
                found += 1
    return f"На компьютере идёт рендер или конвертация (ffmpeg ×{found}): ничего тяжёлого не запускай." if found else ""


# ------------------------------------------------------------------------------ петля
class Autorun:
    SOURCE = SOURCE

    def __init__(self, core, journal=JOURNAL, clock=time.time, plans=PLANS, *, step_clock=time.monotonic):
        self.core = core
        self.journal = Path(journal)
        self.clock = clock
        self.step_clock = step_clock
        self.plans = Path(plans)
        self.on = False
        self.running = False               # идёт её шаг (system_turn с source="auto")
        self.jobs = JobFlow(self)
        self.task_id = None
        self.task = ""                     # его слова: что сделать
        self.next_step = ""                # что она записала на следующий шаг
        self.next_at = 0.0                 # когда будить по монотонным часам
        self.paused_until = 0.0            # после его сообщения
        self.paused = ""                   # причина текущей паузы (для окна)
        self._countdown_at = 0.0            # когда сменить явную паузу на отсчёт 30 секунд
        self._timer = None
        self.started = 0.0
        self.steps = 0                     # шагов в этом запуске
        self.study_requested = False       # владелец явно запустил исследование по теме
        self._study_epoch = 0               # предыдущий шаг не перевыставит таймер после смены темы
        self.batch_steps = 0
        self.steps_at: list[float] = []    # когда были шаги (для предела в час)
        self.stalls = 0                    # шагов подряд без прогресса
        self._recent_attempts = []
        self.last_error = ""               # последняя ошибка прошлого шага
        self.last_fp: tuple | None = None  # набор вызовов прошлого шага
        self.interrupted = ""              # чем оборван текущий шаг: message | stop
        self.cut = ""                      # прошлый шаг оборвало его сообщение (скажем в следующем)
        self.last_log = ""                 # последний мини-лог (подсказка кнопки в чате)
        self.actions: list[dict] = []      # журнал действий (для окна после загрузки)
        self._aid = 0
        self._by_tid: dict[str, int] = {}  # id вызова инструмента → номер строки журнала
        self._fp: set = set()
        self._errors: list[str] = []
        self._ok = 0
        self._plan_sig: str | None = None
        self._pending: dict | None = None

    def pref(self, key: str, default=None):
        return self.core.prefs.get(key, default)

    def plan_sig(self) -> str | None:
        """Изменился ли её план (memory/cold/plans.md): отпечаток содержимого (не времени
        файла: та же запись, записанная заново, — не прогресс). None — файла нет."""
        try:
            return hashlib.sha1(self.plans.read_bytes()).hexdigest()
        except OSError:
            return None

    # ------------------------------------------------------------------ состояние
    @property
    def waiting_for_job(self) -> bool:
        return self.on and not self.running and not self.task and not self.study_requested

    def managed_study(self):
        if self.on and self.study_requested and not self.task and not config.DEV:
            study = getattr(self.core, "study", None)
            if study is not None and study.state().get("direction"):
                return study
        return None

    def public(self) -> dict:
        study = self.managed_study()
        running = self.running or bool(study and study.running_in_autorun())
        remaining = max(0.0, self.next_at - self.step_clock()) if self.on and not running else 0.0
        state = study.state() if study is not None else {}
        return {"on": self.on, "running": running, "step": self.steps,
                "study": study is not None,
                "waiting": self.waiting_for_job,
                "study_phase": STUDY_PHASE_LABELS.get(state.get("phase"), ""),
                "study_status": state.get("status") or "",
                "study_direction": state.get("direction") or "",
                "next_in": math.ceil(remaining), "next_ms": math.ceil(remaining * 1000),
                "paused": self.paused, "last": self.last_log[-300:],
                "ask": bool(self.pref("auto_ask", True))}

    def push(self) -> None:
        self.core._push({"type": "auto", **self.public()})

    def log(self, event: str, **fields) -> None:
        rec = {"ts": round(self.clock(), 1), "event": event}
        rec.update(fields)
        try:
            self.journal.parent.mkdir(parents=True, exist_ok=True)
            with open(self.journal, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
            self._trim()
        except OSError as e:
            log.warning("авторежим: журнал не записался: %s", e)
        log.info("авторежим: %s %s", event, " ".join(f"{k}={v}" for k, v in fields.items())[:200])

    def _trim(self) -> None:
        try:
            if self.journal.stat().st_size < 600_000:
                return
            lines = self.journal.read_text("utf-8").splitlines()[-JOURNAL_KEEP:]
            self.journal.write_text("\n".join(lines) + "\n", "utf-8")
        except OSError:
            pass

    def records(self) -> list[dict]:
        out = []
        try:
            for ln in self.journal.read_text("utf-8").splitlines():
                try:
                    r = json.loads(ln)
                except ValueError:
                    continue
                if isinstance(r, dict):
                    out.append(r)
        except OSError:
            pass
        return out

    def status_text(self) -> str:
        p = self.public()
        cap = int(self.pref("auto_max_steps", 40))
        if p["on"]:
            state = ("идёт шаг самообучения" if p["study"] and p["running"] else
                     f"работает — шаг {self.steps}" if p["running"] else
                     self.paused if p["study"] and self.paused else
                     f"пауза: {self.paused}" if self.paused else
                     f"следующий шаг через {p['next_in']} с")
            if p["study"] and self.paused and p["next_in"] > STEP_INTERVAL:
                state += f" до {datetime.fromtimestamp(self.clock() + p['next_in']):%H:%M:%S}"
            head = [f"Авторежим включён с {prompts.human_time(self.started)}: {state}; "
                    f"шагов всего {self.steps}, в текущей серии {self.batch_steps} из {cap}."]
            if self.task:
                head.append(f"Дело от хозяина: «{self.task[:300]}»")
            elif p["study"]:
                head.append("Study изучает заданную тему. Ход — в heather-ctl study.")
                if p["study_direction"]:
                    head.append(f"Тема: «{p['study_direction']}».")
            if self.next_step:
                head.append(f"Её следующий шаг: «{self.next_step[:200]}»")
        else:
            head = ["Авторежим выключен."]
        recs = self.records()[-15:]
        if recs:
            head.append("Последние решения:")
            head += [f"  {prompts.human_time(r['ts'])[-5:]} {r.get('event')}"
                     + (f" ({r.get('why')})" if r.get("why") else "")
                     + (f": {str(r.get('next'))[:120]}" if r.get("next") else "") for r in recs]
        return "\n".join(head)

    # ------------------------------------------------------------------ включить / выключить
    def enable(self, *, study_only: bool = False, resume=None) -> dict:
        if self.on and not (study_only and self.waiting_for_job):
            return {"ok": True, "result": "Авторежим уже включён."}
        study = getattr(self.core, "study", None)
        if study_only and (study is None or config.DEV or not study.state().get("direction")):
            return {"ok": False, "result": "Сначала укажи тему самообучения."}
        now = self.clock()
        last = None if study_only else self.core.store.last_message("user")
        # Уже принятое программой распоряжение не запускаем заново после ручной остановки.
        fresh = (last is not None and now - float(last["ts"]) < TASK_FRESH_SEC
                 and last["id"] not in self.core.store.get(session_activity.OWNER_INPUT_KEY, [])
                 and last["id"] not in session_activity.rejected_ids(self.core.store))
        waiting = self.jobs.log.jobs(1) if self.jobs.log and not study_only else []
        if waiting:
            fresh = False
            if self.jobs.log.waiting(waiting[0]["mid"]):
                return {"ok": False, "result": "Жду уже принятую генерацию. Повторно заказ не отправляю."}
            if waiting[0]["status"] == "check" and resume != waiting[0]["mid"]:
                return {"ok": False, "result": "Шаг мог выполниться. Проверь результат и продолжи из раздела «Сейчас»."}
        if fresh and study is not None and not config.DEV and last.get("source") == "chat" and not last.get("attachments"):
            if direction := study_topic(last["text"]):
                return {"ok": True, "result": self.start_study(direction)}
        self.on = True
        self.started, self.steps, self.batch_steps = now, 0, 0
        self.study_requested = study_only
        self.steps_at = []
        self.stalls, self.last_error, self.last_fp = 0, "", None
        self.next_step, self.paused, self.cut = "", "", ""
        if not self.running:
            self.interrupted = ""
        self.paused_until = 0.0
        self._by_tid = {}
        self.task_id = last.get("id") if fresh else None
        self.task = str(last["text"])[:TASK_MAX] if fresh else ""
        if not study_only:
            self.jobs.start(last if fresh else None, resume)
        if study is not None and not self.waiting_for_job:
            study.cancel_step()
        self._schedule(self.step_clock())
        self.log("on", task_len=len(self.task), study_only=study_only)
        self.push()
        if study_only:
            return {"ok": True, "result": "Авторежим включён. Продолжаю самообучение по заданной теме."}
        if not self.task:
            return {"ok": True, "result": f"Авторежим включён. {WAITING_FOR_JOB}."}
        return {"ok": True, "result": "Авторежим включён: отсчёт до следующего шага — 30 секунд."}

    def start_study(self, direction: str) -> str:
        study = getattr(self.core, "study", None)
        if study is None or config.DEV:
            return "Самообучение с поиском доступно в рабочем экземпляре Хизер."
        if not direction.strip():
            return "Укажи тему самообучения."
        changed = study.set_autorun_direction(direction)
        if self.on and self.jobs.active():
            interrupted = self.running and getattr(self.core, "turn_used_tool", False)
            self.jobs.checkpoint("check" if interrupted else "paused", "Переключение на самообучение")
        if self.managed_study() is not None and self.study_requested and not changed:
            return f"Я уже изучаю тему «{direction}». Продолжу с текущего шага."
        self.core.store.set(STUDY_REQUESTED, True)
        self.study_requested = True
        if not self.on:
            self.enable(study_only=True)
        else:
            self._study_epoch += 1
            self.task_id = None
            self.task = self.next_step = self.paused = ""
            self.paused_until = 0.0
            if self.running:
                self.interrupted = "message"
                self.core.abort_auto_turn()
            self._schedule(self.step_clock())
            self.log("study_started_from_chat", changed=changed)
            self.push()
        return (f"Начинаю самообучение по теме «{direction}». "
                "Буду углубляться по шагам и рассказывать в чате, что удалось проверить.")

    def resume_study(self) -> None:
        study = getattr(self.core, "study", None)
        if (not self.on and not config.DEV and self.core.store.get(STUDY_REQUESTED) is True
                and study is not None and study.state().get("direction")):
            self.study_requested = True
            self.enable(study_only=True)

    def disable(self, why: str, *, review=False) -> None:
        was = self.on
        self.jobs.switching = False
        self.jobs.clarification = None
        if was and self.jobs.active():
            uncertain = self.running and getattr(self.core, "turn_used_tool", False)
            self.jobs.checkpoint("check" if review or uncertain else "paused", why)
        if self.study_requested or self.core.store.get(STUDY_REQUESTED) is True:
            self.core.store.set(STUDY_REQUESTED, False)
        self.study_requested = False
        self._study_epoch += 1
        self.on = False
        self.paused = ""
        self.next_at = 0.0
        self._countdown_at = 0.0
        self.close()
        study = getattr(self.core, "study", None)
        if study is not None:
            study.cancel_autorun_step()
        if self.running:
            self.interrupted = "stop"
            self.core.abort_auto_turn()
        if was:
            self.log("off", why=why)
        self.push()

    def toggle(self) -> dict:
        if self.on:
            self.disable("кнопка")
            self.core._note("Авторежим остановлен.")
            return {"ok": True, "result": "Авторежим остановлен."}
        return self.enable()

    def on_user(self, text: str, msg_id=None) -> None:
        """Разговор прерывает фоновый шаг, но сам по себе не меняет поручение."""
        if not self.on:
            return
        study = self.managed_study()
        if study is not None:
            study.cancel_autorun_step()
            self._study_epoch += 1
            self._schedule(self.step_clock())
            self.push()
            return
        if not self.jobs.log and not worklog.aside(text):
            self.task_id = msg_id
            self.task = str(text).strip()[:TASK_MAX]
            self.next_step = ""
            self.stalls, self.last_error, self.last_fp = 0, "", None
        if self.steps and self.task:
            now = self.step_clock()
            self.paused_until = now + float(self.pref("auto_pause_minutes", 10)) * 60
            self.paused = "после твоего сообщения" if self.paused_until > now else ""
            if not self.running:
                self._schedule(now)
        if self.running:
            self.interrupted = "message"
            self.core.abort_auto_turn()
        self.push()

    # ------------------------------------------------------------------ журнал действий
    def _action(self, text: str, ok=None, note: str = "", tid: str | None = None) -> dict:
        self._aid += 1
        a = {"id": self._aid, "ts": self.clock(), "text": text, "ok": ok, "note": note}
        self.actions.append(a)
        del self.actions[:-ACTIONS_KEEP]
        if tid:
            self._by_tid[tid] = a["id"]
        self.core._push({"type": "action", "action": dict(a)})
        return a

    def _action_result(self, aid: int, ok: bool, note: str = "") -> None:
        for action in reversed(self.actions):
            if action["id"] == aid:
                action["ok"], action["note"] = ok, note
                self.core._push({"type": "action", "action": {"id": aid, "ok": ok, "note": note}})
                break

    @contextmanager
    def chat_action(self, text: str):
        action = self._action(text)
        outcome = {"ok": True, "note": ""}
        try:
            yield outcome
        except asyncio.CancelledError:
            outcome.update(ok=False, note="Шаг прерван.")
            raise
        except Exception:
            outcome.update(ok=False, note=outcome.get("note") or "Действие завершилось ошибкой.")
            raise
        finally:
            self._action_result(action["id"], **outcome)

    def on_tool(self, name: str, args: dict, tid: str | None = None) -> None:
        """Она вызвала инструмент. В шаге — учёт для «есть прогресс»; пока авторежим включён —
        строка в журнал действий в чате."""
        args = args if isinstance(args, dict) else {}
        if self.running and name.removeprefix("mcp__heather__") not in HIDDEN:
            self._fp.add(fingerprint(name, args))
        if not self.on:
            return
        text = action_text(name, args)
        if text:
            self._action(text, tid=tid)

    def on_result(self, ev: dict) -> None:
        """Инструмент отработал (ev — событие tool_result от ChatProcess)."""
        name = str(ev.get("name") or "")
        error = bool(ev.get("error"))
        head = str(ev.get("text") or "")[:300]
        if self.running and name.removeprefix("mcp__heather__") not in HIDDEN:
            if error:
                self._errors.append(head)
            else:
                self._ok += 1
        if self.on:
            aid = self._by_tid.pop(str(ev.get("id") or ""), None)
            if aid is not None:
                self._action_result(aid, not error, " ".join(head.split())[:200] if error else "")

    def note_action(self, text: str) -> None:
        """Строка в журнал от программы (например: «разрешено без кнопки: …»)."""
        if self.on:
            self._action(text, ok=True)

    def forget(self, since: float, until: float, messages=()) -> None:
        self.actions = [a for a in self.actions if not since <= a["ts"] <= until]
        self._by_tid = {k: a for k, a in self._by_tid.items() if a in self.actions}
        erased = {m["id"] for m in messages if m["role"] == "user"}
        if erased:
            self.jobs.clarification = None
        row = self.jobs.log.details(self.task_id) if self.task_id and self.jobs.log else None
        if self.task_id in erased or (row and row["reason"] == "Изменена история"):
            self.task_id = None
            self.task = self.next_step = ""
            self.last_error, self.last_fp = "", None
            self.disable("удалено поручение")

    # ------------------------------------------------------------------ будить или нет
    def gate(self, now: float) -> str:
        """Почему шага сейчас нет ("" — можно)."""
        core = self.core
        if core.recording:
            return "идёт запись экрана"
        if getattr(core, "screen_locked", False):
            return "экран заблокирован"
        resumed = float(getattr(core, "resumed_at", 0) or 0)
        if resumed and now - resumed < RESUME_SEC:
            return "компьютер только проснулся"
        a, b = str(self.pref("auto_quiet_from", "00:30")), str(self.pref("auto_quiet_to", "08:00"))
        if in_quiet_hours(a, b, now):
            return f"тихие часы ({a}–{b})"
        return ""

    def close(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _arm(self, at: float) -> None:
        self.close()
        loop = self.core.loop
        if loop is not None and not getattr(self.core, "stopping", False):
            self._timer = loop.call_later(max(0.0, at - self.step_clock()), self._due)

    def _due(self) -> None:
        self._timer = None
        self.core.spawn(self.tick())

    def _pause(self, reason: str) -> None:
        if reason != self.paused:
            self.paused = reason
            self.log("pause", why=reason)
            self.push()

    async def tick(self) -> None:
        """Срабатывание собственного таймера авторежима."""
        if not self.on or self.running or getattr(self.core, "stopping", False):
            return
        if not self.task and self.managed_study() is None:
            self._wait_for_job()
            return
        now = self.step_clock()
        if self._countdown_at and now >= self._countdown_at:
            self._countdown_at = 0.0
            self.paused = ""
            self.push()
        if now < self.next_at:
            self._arm(self._countdown_at or self.next_at)
            return
        if now < self.paused_until:
            self._schedule(now)
            return
        core = self.core
        if getattr(core, "_pending_owner_turns", 0) or core.turn_lock.locked() or getattr(core, "sleeping", False):
            self._pause("Хизер занята")
            self._arm(now + BUSY_RECHECK_SEC)
            return
        reason = self.gate(self.clock())
        if reason:
            self._pause(reason)
            self.next_at = now + RECHECK_SEC
            self._arm(self.next_at)
            return
        study = self.managed_study()
        previous = getattr(core, "study", None)
        if study is None and previous is not None and previous.running_in_autorun():
            self._arm(now + BUSY_RECHECK_SEC)
            return
        if study is not None:
            await self._study_tick(study)
            return
        await self._step()

    async def _study_tick(self, study) -> None:
        if study.running_in_autorun():
            self._arm(self.step_clock() + BUSY_RECHECK_SEC)
            return
        epoch = self._study_epoch
        self.close()
        task = study.tick(via_autorun=True)
        if task is not None:
            self.paused = ""
            self.push()
            # Исключение уже пишет Core.spawn. Таймер должен пережить сбой и отмену шага.
            outcome, = await asyncio.gather(task, return_exceptions=True)
        else:
            outcome = None
        if (self._study_epoch != epoch or self.managed_study() is not study
                or getattr(self.core, "stopping", False)):
            return
        reason, delay = study.autorun_wait()
        if isinstance(outcome, Exception):
            reason, delay = "сбой шага самообучения", RECOVERY_SEC
        now = self.step_clock()
        if task is None and not delay:
            delay = BUSY_RECHECK_SEC
        self.next_at = max(now + delay, self.paused_until)
        self._arm(self.next_at)
        if reason and reason != self.paused:
            self.log("study_wait", why=reason, seconds=math.ceil(delay))
        self.paused = reason
        self.push()

    def study_event(self) -> None:
        study = self.managed_study()
        if study is not None and not study.running_in_autorun():
            now = self.step_clock()
            self.next_at = max(now, self.paused_until)
            self._arm(self.next_at)
            self.push()

    def _wait_for_job(self) -> None:
        self.close()
        self.next_at = self._countdown_at = self.paused_until = 0.0
        self.paused = WAITING_FOR_JOB

    def _schedule(self, now: float) -> None:
        start = max(now, self.paused_until)
        study = self.managed_study()
        if study is not None:
            self._countdown_at = 0.0
            self.next_at = start
            self._arm(start)
            return
        if not self.task:
            self._wait_for_job()
            return
        hour = int(self.pref("auto_per_hour", 12))
        recent = sorted(t for t in self.steps_at if now - t < 3600)
        self.steps_at = recent
        reason = self.paused or "после твоего сообщения"
        if hour > 0 and len(recent) >= hour and recent[-hour] + 3600 > start:
            start = recent[-hour] + 3600
            reason = f"предел шагов в час ({hour})"
        self.paused = reason if start > now else ""
        self._countdown_at = start if start > now else 0.0
        self.next_at = start + STEP_INTERVAL
        self._arm(self._countdown_at or self.next_at)

    # ------------------------------------------------------------------ шаг
    async def _step(self) -> None:
        if not self.task:
            return
        self.jobs.result_id = None
        self.jobs.review_reason = ""
        if self.jobs.active() and not self.jobs.log.change(self.task_id, "running", expected="active"):
            self.disable("изменилась история поручения")
            return
        self.close()
        self.running = True
        self.steps += 1
        self.batch_steps += 1
        self.steps_at.append(self.step_clock())
        self._by_tid = {}
        self._fp, self._errors, self._ok = set(), [], 0
        self._pending = None
        self._plan_sig = self.plan_sig()
        self.paused = ""
        self.push()
        self.log("step", n=self.steps)
        cut, self.cut = self.cut, ""
        try:
            await self.core.system_turn(self.wake_text(cut), SOURCE)
        except Exception:  # noqa: BLE001
            log.exception("авторежим: шаг упал")
            if self.running:
                self.core.turn_failed = True
                self.after_turn(SOURCE)

    def after_turn(self, source: str) -> None:
        """Её ход кончился (любой). Для шага — разбор и следующий; для её ответа хозяину —
        новая пауза; для прочего — если время шага пропущено, назначить снова."""
        core = self.core
        if source == SOURCE:
            self.running = False
            why, self.interrupted = self.interrupted, ""
            if not self.on:
                return
            now = self.step_clock()
            if self.jobs.switching:
                self.jobs.switching = False
                if self.jobs.prioritize():
                    return
                why = "message"
            if why == "stop":
                self._schedule(now)
                self.push()
                return
            if self.jobs.active() and (self.jobs.review_reason or (
                    (why or core.turn_slept or core.turn_failed) and getattr(core, "turn_used_tool", False))):
                reason = self.jobs.review_reason or "Шаг прервался после вызова инструмента"
                self.disable(reason, review=True)
                core._note(reason + ". Проверь результат перед продолжением в разделе «Сейчас».")
                return
            if self.jobs.active() and (why == "message" or core.turn_slept or core.turn_failed
                                       or not (self._pending and self._pending["done"])):
                self.jobs.checkpoint("active")
            if why == "message":
                self.log("cut", n=self.steps, why="его сообщение")
                self.cut = "message"
                self._schedule(now)
                return
            if core.turn_slept:
                self.log("cut", n=self.steps, why="сон компьютера")
                self._schedule(now)
                return
            self._step_done(now)
            return
        if not self.on or self.running:
            return
        now = self.step_clock()
        if source in ("chat", "deep") or self.next_at <= now:
            self._schedule(now)
            self.push()

    def _step_done(self, now: float) -> None:
        core = self.core
        pending, self._pending = self._pending, None
        if not core.turn_failed and pending and pending["done"]:
            if not self.jobs.checkpoint("done"):
                self.disable("состояние поручения изменилось")
                return
            if self.jobs.active():
                reminders.trigger(core, "job")
            self.task_id = None
            self.task = self.next_step = ""
            if self.jobs.take_next():
                self.log("next_owner", n=self.steps)
            elif self.managed_study() is not None:
                self.log("study_handoff", n=self.steps)
            else:
                self.log("waiting", n=self.steps)
            self.stalls, self.last_error, self.last_fp = 0, "", None
            self._continue(now)
            return
        if pending and pending.get("next"):
            self.next_step = pending["next"]
            self.jobs.checkpoint("active")
        if core.turn_failed:
            if getattr(core, "turn_used_tool", False):
                self.disable("результат действия неизвестен")
                core._note("Авторежим остановлен. Связь оборвалась после вызова инструмента. Проверь результат перед повтором.")
                return
            self.stalls += 1
            self.log("step_end", n=self.steps, stalls=self.stalls, same_error=False,
                     how="связь с моделью оборвалась")
            if self.stalls == 1:
                self.note_action("Шаг прерван из-за сбоя модели. Повторю текущую задачу.")
            self.paused = "жду повтор после сбоя модели"
            self._continue(now, RECOVERY_SEC if self.stalls >= STALLS_MAX else 0)
            return
        fp = tuple(sorted(self._fp))
        progress = ((self._ok > 0 and fp != self.last_fp)
                    or (self._plan_sig is not None and self.plan_sig() != self._plan_sig))
        self.stalls = 0 if progress else self.stalls + 1
        if fp and self._plan_sig is not None and self.plan_sig() == self._plan_sig:
            history = getattr(self, "_recent_attempts", [])
            if len(history) >= 3 and history[-2] == fp and history[-1] == history[-3] != fp:
                self._recent_attempts = []
                self._recover("чередуются одни и те же две попытки без изменения плана")
                return
            self._recent_attempts = (history + [fp])[-3:]
        else:
            self._recent_attempts = []
        self.last_fp = fp
        err = self._errors[-1] if self._errors else ""
        same = bool(err) and err == self.last_error
        self.last_error = err
        how = ("вызовов %d, удалось %d, ошибок %d" % (len(fp), self._ok, len(self._errors)))
        self.log("step_end", n=self.steps, stalls=self.stalls, same_error=same, how=how)
        if same:
            self._recover("одна и та же ошибка два шага подряд")
            return
        if self.stalls >= STALLS_MAX:
            self._recover("два шага подряд без прогресса")
            return
        self._continue(now)

    def _recover(self, why: str) -> None:
        self.disable(why)
        self.core._note("Поручение на паузе. " + why)

    def _continue(self, now: float, delay: float = 0) -> None:
        cap = int(self.pref("auto_max_steps", 40))
        if cap > 0 and self.batch_steps >= cap:
            self.batch_steps = 0
            self.paused = f"предел шагов серии ({cap})"
            self.log("batch_pause", n=self.steps, why=self.paused)
            delay = max(delay, BATCH_PAUSE_SEC)
        self.paused_until = max(self.paused_until, now + delay)
        self._schedule(now)
        self.push()

    def finish(self, args: dict) -> dict:
        """finish_wake в шаге авторежима: мини-лог, следующий шаг или «дело закончено»."""
        message = str(args.get("message") or "").strip()
        summary = str(args.get("summary") or "")[:300]
        nxt = str(args.get("next_step") or "").strip()[:NEXT_MAX]
        done = args.get("done") is True
        rejected = ""
        if done and self.jobs.active() and not message:
            done = False
            rejected = "для поручения владельца нужен проверяемый итог в message"
            nxt = "Проверь результат и сообщи, что получилось."
        self.core.turn_finish = {"silent": not message, "summary": summary, "message": message}
        self._pending = {"done": done, "next": nxt}
        if message:
            self.last_log = message
        if rejected:
            text = f"Текущая цель остаётся открытой: {rejected}. Следующий шаг: {nxt}"
        elif done:
            text = "Записала итог поручения."
        elif nxt:
            left = max(0, int(self.pref("auto_max_steps", 40)) - self.batch_steps)
            text = (f"Записала. Следующий шаг — «{nxt[:120]}», после 30-секундного отсчёта"
                    f" (осталось шагов: {left}).")
        else:
            text = ("Записала. next_step не был: следующий шаг придумай сама, когда я тебя "
                    "разбужу, — или закончи вызовом finish_wake с done: true, если дело сделано.")
        self.log("finish", n=self.steps, done=done, next=nxt[:200], message_len=len(message))
        return {"ok": True, "result": text + " Хозяину уйдёт только message. Больше ничего не пиши."}

    def wake_text(self, cut: str = "") -> str:
        cap = int(self.pref("auto_max_steps", 40))
        core = self.core
        owner = "Хозяина сейчас нет за компьютером." if getattr(core, "away", False) \
            else "Хозяин сейчас за компьютером."
        return prompts.autorun_wake(
            step=self.steps, left=max(0, cap - self.batch_steps), task=self.task,
            next_step=self.next_step, cut=cut == "message",
            ask=bool(self.pref("auto_ask", True)), owner=owner, heavy=heavy_running())
