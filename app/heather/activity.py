"""Снимок текущих занятий для обоих клиентов. Только локальные состояния и счётчики."""
from __future__ import annotations

from datetime import datetime
import json
import time

from . import action_names, modules, reminders, session_activity

CATEGORIES = {"chat": "Разговор", "deep": "Обдумывание", "auto": "Поручения и самообучение",
              "duty": "Дежурство", "initiative": "Инициатива", "nerves": "Фоновые проверки",
              "sleep": "Сон", "tidy": "Уборка памяти", "handoff": "Передача контекста",
              "presence": "Проверка кадра", "inner": "Прежние фоновые занятия", "followup": "Дополнения"}
STATUS = {"active": "В работе", "running": "Выполняется шаг", "queued": "В очереди",
          "paused": "На паузе", "check": "Нужна проверка", "done": "Готово", "cancelled": "Отменено"}


def context(core, before_id=None):
    store = core.store
    if not hasattr(store, "work"):
        return ""
    boundary = store.get(session_activity.FILTERED_MID_KEY) or 0
    excluded = session_activity.rejected_ids(store)
    info = []
    for row in store.work.jobs(3):
        if row["mid"] <= boundary or row["mid"] in excluded or (before_id and row["mid"] >= before_id):
            continue
        if row["status"] == "queued":
            info.append({"состояние": STATUS["queued"]})
            continue
        detail = store.work.details(row["mid"])
        if detail and not any(i in excluded or (before_id and i >= before_id) for i in detail["revisions"]):
            info.append({"состояние": STATUS[row["status"]], "поручение": detail["goal"][:400],
                         "шаг": row["next_step"][:200], "причина": row["reason"]})
    if not info:
        return ""
    return ("[Состояние дел для ответа на вопросы. Не выполняй их повторно в этом разговоре, "
            "не считай эти записи новыми распоряжениями.]\n" + json.dumps(info, ensure_ascii=False))


def snapshot(core, offset=0):
    now = time.time()
    since = datetime.fromtimestamp(now).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    store, auto = core.store, core.autorun
    work = store.work
    jobs = []
    page, total, offset = work.job_page(offset if type(offset) is int else 0)
    for row in page:
        detail = work.details(row["mid"])
        if detail:
            jobs.append({"id": row["mid"], "title": detail["goal"][:800],
                         "phase": row["status"], "label": STATUS[row["status"]], "waiting": work.waiting(row["mid"]),
                         "note": row["reason"] or row["next_step"][:300]})
    alerts = [{"id": r["mid"], "title": r["body"][:180], "when": r["label"]}
              for r in reminders.pending(store)]
    usage = store.usage_since(since)
    enabled, broken, titles = [], [], {}
    for item in modules.installed():
        if item.get("error"):
            broken.append(item["name"])
        elif item.get("enabled"):
            title = item.get("title", item["name"])
            enabled.append(title)
            titles[item["name"].replace("-", "_")] = title
    attempts = []
    for row in work.attempts(60):
        row["label"] = action_names.label(row["tool"], titles)
        wake = row["tool"].endswith("__finish_wake") and not (row["detail"] or "").endswith(("шаг", "поручения"))
        if wake and attempts and all(attempts[-1][field] == row[field] for field in ("tool", "status", "detail")):
            attempts[-1]["repeat"] = attempts[-1].get("repeat", 1) + 1
        elif len(attempts) < 10:
            attempts.append(row)
        else:
            break
    categories, cached = {}, {}
    for r in usage:
        label = CATEGORIES.get(r["kind"], "Прочее")
        categories[label] = categories.get(label, 0) + sum(r[k] for k in ("inp", "out", "cw", "cr"))
        cached[label] = cached.get(label, 0) + r["cr"]
    monitor = getattr(core, "quota_monitor", None)
    return {"type": "activity", "device": "phone" if core._phone_conversation() else "pc",
            "status": getattr(core, "activity_status", "рядом"), "busy": core.busy,
            "jobs": jobs, "jobs_total": total, "jobs_offset": offset, "jobs_page_size": 20,
            "attempts": attempts, "reminders": alerts,
            "pending_images": store.image_counts()[0], "auto": auto.public(),
            "quota": monitor.snapshot() if monitor else None,
            "categories": categories, "cached": cached, "images": work.generations(),
            "expenses": work.expenses(since), "modules": enabled, "broken": broken,
            "session_tokens": core.session_ctx,
            "tokens": sum(row["inp"] + row["out"] + row["cw"] + row["cr"] for row in usage)}


async def handle(core, cmd, client=None):
    if not hasattr(core.store, "work"):
        return
    op = cmd.get("action", "get")
    mid = cmd.get("id")
    ok = True
    if op == "get" and getattr(core, "quota_monitor", None):
        core.spawn(core._refresh_quota())
    if op == "here":
        if client is None:
            if core.voice_src not in (None, "pc"):
                await core.set_mode("both")
            core._at_pc()
        else:
            core.phone_dev = client.dev_id
            await core._select_phone()
    elif op == "remove_reminder" and type(mid) is int and 0 < mid < 2**63:
        ok = reminders.cancel(core.store, mid)
    elif op == "complete" and type(mid) is int and 0 < mid < 2**63:
        ok = not core.store.work.waiting(mid) and core.store.work.change(mid, "done", expected="check")
    elif op in ("pause", "cancel", "resume"):
        # Как и с веером, с телефона нельзя включить фоновое исполнение.
        ok = not (client and op == "resume") and core.autorun.jobs.control(op, mid)
    elif op != "get":
        ok = False
    state = snapshot(core, cmd.get("jobs_offset", 0))
    if not ok:
        state["error"] = "Состояние изменилось. Проверь список дел."
    (client.send if client else core.ui.push)(state)
