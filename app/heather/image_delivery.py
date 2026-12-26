"""Доставка по уже полученному номеру. Проверки проходят без повторной генерации."""
from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import datetime
from pathlib import Path

from . import inline_img, modules, session_activity, visual

log = logging.getLogger(__name__)
_FILENAME = re.compile(r"[0-9]{8}-[0-9]{6}-[a-f0-9]{4}\.(?:png|jpg|webp)")
_JOB = re.compile(r"[A-Za-z0-9_.:-]{1,128}")


def owner_message(core):
    if core.turn_source == "auto":
        return core.autorun.jobs.active()
    return core.turn_practical_message if core.turn_source == "chat" else None


def register(core, jobs, signatures=None) -> None:
    mid = owner_message(core)
    if not mid or not hasattr(core.store, "watch_image"):
        return
    for job in jobs:
        if isinstance(job, str) and _JOB.fullmatch(job) and job not in (".", ".."):
            evidence = getattr(core, "turn_evidence", None)
            attempt = evidence.register_image(job, signatures) if evidence else None
            core.store.watch_image(job, mid, attempt)


async def _deliver(core, client, item, now):
    store = core.store
    job = item["job"]
    expired = now - item["created"] >= 86400
    store.defer_image(job, now + min(600, 20 * 2 ** min(5, item["attempts"])))
    if item["owner_id"] in session_activity.rejected_ids(store):
        store.close_image(job)
        return
    when = datetime.fromtimestamp(item["created"]).strftime("%d.%m в %H:%M")
    if not item["delivered"]:
        if not expired:
            _, _, data = await client.call_structured("image_gen_status", {"task_id": job})
            state = data.get("state")
            if state not in {"ready", "failed", "missing"}:
                return
        else:
            state = "expired"
        if core.stopping:
            return
        async with core.turn_lock:
            if item["owner_id"] in session_activity.rejected_ids(store):
                store.close_image(job)
                return
            if not store.message(item["owner_id"]):
                return  # во время ожидания забыли переписку
            if state != "ready":
                explanation = "Задача завершилась без картинки." if state == "failed" else (
                    "Не удалось подтвердить получение картинки.")
                msg = store.add_message("note", f"Запрос от {when}. {explanation} Повторно не отправляла.",
                                        image_job=job)
                store.close_image(job)
                if msg:
                    core._push({"type": "message", "message": core._ui_msg(msg)})
                return
            store.work.payment(job, data.get("cost"), item["owner_id"])
            name = data.get("name")
            if not isinstance(name, str) or not _FILENAME.fullmatch(name):
                return
            text, atts = await asyncio.to_thread(inline_img.prepare,
                f"Готова картинка по запросу от {when}.\n[img:tmp/gen/{name}]")
            if not atts:
                return  # копия не сохранена, не подтверждаем доставку
            if hasattr(store.work, "verified"):
                request = (store.message(item["owner_id"]) or {}).get("text", "")
                check = await asyncio.to_thread(visual.inspect, name, request)
                store.work.verified(check, job=job)
            msg = core._publish_heather(text, atts, source="image_delivery", image_job=job)
            if not msg:
                Path(atts[0]["path"]).unlink(missing_ok=True)
                return
        await core.present(msg, from_chat=True, spoken=True)
    # При падении после публикации останется только подтверждение, без второго сообщения.
    if not expired:
        _, _, data = await client.call_structured("image_gen_status", {"task_id": job, "ack": True})
        if data.get("state") not in ("missing", "delivered"):
            return
    store.close_image(job)


async def check(core, now: float) -> None:
    jobs = core.store.due_images(now)
    if not jobs or core.turn_lock.locked():
        return
    async with modules.ModuleTools("image-gen", timeout=100, args=("--delivery",)) as client:
        for item in jobs:
            if core.stopping or core.turn_lock.locked():
                break
            await _deliver(core, client, item, now)


async def run(core) -> None:
    await core._recovered.wait()
    while not core.stopping:
        await asyncio.sleep(15)
        try:
            await check(core, time.time())
        except Exception as exc:
            log.warning("Проверка отложенной картинки прервана (%s)", type(exc).__name__)
