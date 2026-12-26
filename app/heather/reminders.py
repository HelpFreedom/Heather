"""Однократные напоминания по событиям приложения. Модель для доставки не требуется."""
from __future__ import annotations

from datetime import datetime, timedelta
import re
import time

from . import inline_img

_PATTERNS = {
    "return": r"(?:я )?(?:вернусь|приду|сяду)(?: (?:к|за) (?:компьютер[ау]?|комп[ау]?|пк))?",
    "record": r"(?:(?:я )?(?:закончу|остановлю|выключу|завершу) запись|(?:закончится|завершится) запись)(?: экрана)?",
    "free": r"(?:я )?(?:буду свобод(?:ен|на)|освобожусь)",
    "research": r"(?:появится результат (?:поиска|исследования)|(?:закончится|завершится) (?:поиск|исследование))",
    "image": r"(?:(?:будет готова|прид[её]т) картинка|картинка будет готова|закончится генерация)",
    "done": r"(?:(?:ты )?(?:закончишь|выполнишь) (?:это |текущее )?(?:дело|поручение|задание)|"
            r"(?:дело|поручение|задание) будет (?:готово|выполнено))",
    "deadline": r"(?:завтра )?к вечеру (?:это |текущее )?(?:дело|поручение|задание) (?:ещ[её] )?не (?:готово|выполнено|закончено)",
}
LABELS = {"return": "когда ты вернёшься к компьютеру", "record": "после окончания записи экрана",
          "free": "когда ты освободишься", "research": "когда завершится следующий поиск",
          "image": "когда придёт следующая картинка", "done": "по завершении текущего поручения",
          "deadline": "в 18:00, если поручение останется открытым"}
_TRIGGER = r"(?:когда|как только|если)\s+(?:" + "|".join(
    f"(?P<{k}>{v})" for k, v in _PATTERNS.items()) + r")"
_REMIND = r"(?:пожалуйста,?\s+)?(?:напомни|сообщи|скажи)(?: мне)?"
_SEP = r"[\s,:—-]+"
_PATTERNS_FULL = [re.compile(s + r"[ .!?]*$", re.I) for s in (
    _TRIGGER + _SEP + _REMIND + r"(?:[ ,:—-]+(?P<body>.+?))?",
    _REMIND + _SEP + _TRIGGER + r"(?:[ ,:—-]+(?P<body>.+?))?",
    _REMIND + _SEP + r"(?P<body>.+?)" + _SEP + _TRIGGER)]
_SHOW = re.compile(r"(?:покажи |какие (?:у меня )?)?(?:условные напоминания|напоминания по событиям)[.?!]*", re.I)
_CANCEL = re.compile(r"(?:убери|отмени|удали) (?:условное напоминание (?:№|#)?|напоминание №)([0-9]{1,16})[.!]?", re.I)


def label(kind, due):
    if kind == "deadline" and due:
        return f"{datetime.fromtimestamp(due):%d.%m в %H:%M}, если поручение останется открытым"
    return LABELS[kind]


def pending(store):
    with store._lock:
        rows = store._db.execute(
            "SELECT r.*, substr(m.text,r.offset+1,r.until_pos-r.offset) AS body "
            "FROM condition_reminders r JOIN messages m ON m.id=r.mid ORDER BY r.mid").fetchall()
    return [dict(r, label=label(r["kind"], r["due"])) for r in rows]


def cancel(store, mid):
    with store._lock:
        return bool(store._db.execute("DELETE FROM condition_reminders WHERE mid=?", (mid,)).rowcount)


def command(core, msg):
    store, text = core.store, msg["text"]
    if not hasattr(store, "work"):
        return ""
    if _SHOW.fullmatch(text):
        rows = pending(store)
        return "\n".join(f"№{r['mid']} · {r['label']} — {r['body']}" for r in rows) or "Условных напоминаний нет."
    if m := _CANCEL.fullmatch(text):
        store.reply_started(msg["id"])
        return "Напоминание отменено." if cancel(store, int(m[1])) else "Условного напоминания с таким номером нет."
    for pattern in _PATTERNS_FULL:
        m = pattern.fullmatch(text)
        if m:
            break
    else:
        return ""
    kind = next(k for k in _PATTERNS if m[k])
    a, b = m.span("body")
    if a < 0:
        a = b = 0
    if b - a > 800:
        return "Слишком длинный текст для напоминания. Сократи его до 800 символов."
    target, due = None, 0
    if kind in ("done", "deadline"):
        tasks = store.work.jobs(1)
        if not tasks:
            return "Сейчас нет поручения, к которому можно привязать напоминание."
        target = tasks[0]["mid"]
        if kind == "deadline":
            clock = datetime.fromtimestamp(msg["ts"])
            at = clock.replace(hour=18, minute=0, second=0, microsecond=0)
            if m["deadline"].casefold().startswith("завтра ") or at <= clock:
                at += timedelta(days=1)
            due = at.timestamp()
    with store.work.write() as db:
        store.work.started(db, msg["id"])
        db.execute("INSERT OR IGNORE INTO condition_reminders VALUES (?,?,?,?,?,?,?)",
                          (msg["id"], kind, target, int(core.recording if kind == "record" else True), a, b, due))
    return f"Напомню {label(kind, due)}. Номер напоминания — {msg['id']}."


def trigger(core, event, now=None):
    """Вызов на потоке ядра. Запись сообщения и снятие напоминания атомарны."""
    store = core.store
    if not hasattr(store, "work"):
        return
    now = time.time() if now is None else now
    if event == "record_start":
        with store._lock:
            store._db.execute("UPDATE condition_reminders SET armed=1 WHERE kind='record'")
        return
    for row in pending(store):
        kind, mid = row["kind"], row["mid"]
        if kind in ("done", "deadline"):
            if event not in ("tick", "job"):
                continue
            job = store.work.details(row["target"])
            if not job or job["status"] == "cancelled" or kind == "deadline" and job["status"] == "done":
                cancel(store, mid)
                continue
            if not (job["status"] == "done" if kind == "done" else now >= row["due"]):
                continue
        elif kind == "free":
            if (event != "tick" or core.away or core.recording or core.screen_locked or core.busy
                    or core.turn_lock.locked() or core.mode in ("voice", "walk")
                    or any(o.get("fullscreen") for o in core.outputs)):
                continue
        elif kind != event or not row["armed"]:
            continue
        body = inline_img.strip(row["body"]).strip() or row["label"]
        msg = store.add_message("heather", "Напоминание · " + body, source="reminder",
                                reminder=mid, unread=core.view != "chat")
        if msg:
            core._push({"type": "message", "message": core._ui_msg(msg)})
            if not core.recording and not core.screen_locked and not core._phone_conversation():
                core.spawn(core.present(msg, from_chat=True, spoken=True))
