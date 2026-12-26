"""Ночная обработка, передача контекста, удаление истории и резервные копии."""
from __future__ import annotations

import asyncio
from datetime import datetime
import logging
from pathlib import Path
import re
import time
import threading

from . import autorun, claude, config, memlint, polish, prompts, samples, session_activity
from .attention import WAKES_KEY
from .model_session import HANDOFF_KEY, HANDOFF_FRESH_SEC, RECOVERY_IDS_KEY, REJECTED_IDS_KEY
from .turn_context import _ago, _event_text
from .voice import display_text

log = logging.getLogger(__name__)

DAY_RAW_CHARS = 120_000                 # сколько сырья дня даётся сну
BACKUPS_KEEP = 7                        # сколько суточных копий базы хранить
_BACKUP_LOCK = threading.Lock()
ROTATE_KEY = "rotate_pending"           # сессию разговора пора сменить (причина) — в базе


def session_logs_dir() -> Path:
    """Где Claude Code хранит дословные журналы её сессий (по рабочей папке heather/)."""
    return Path.home() / ".claude" / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(config.HOME))


CHAT_HEAD = re.compile(r'\[[^\]\n]{0,160}режим:')


def _forget_logs(since: float, until: float, sid: str | None, folder: Path | None = None) -> int:
    """Удалить журналы сессий разговора, пересекающихся с периодом (и текущей — sid).
    Журнал — один файл на сессию, поэтому с ним уходят и соседние часы той же сессии: только из
    журнала, переписка вне периода в базе остаётся. Прочие сессии не трогает."""
    folder = folder or session_logs_dir()
    n = 0
    for f in folder.glob("*.jsonl") if folder.is_dir() else []:
        try:
            mine = f.stem == sid
            if not mine:
                if f.stat().st_mtime < since:
                    continue                     # кончилась раньше периода
                first, chat = None, False
                with f.open("r", encoding="utf-8", errors="replace") as fh:
                    for i, line in enumerate(fh):
                        if i > 60:
                            break
                        if first is None:
                            m = re.search(r'"timestamp":"([^"]+)"', line)
                            if m:
                                first = datetime.fromisoformat(
                                    m.group(1).replace("Z", "+00:00")).timestamp()
                        if '"type":"user"' in line and CHAT_HEAD.search(line):
                            chat = True
                        if first is not None and chat:
                            break
                if not chat or first is None or first > until:
                    continue
            f.unlink()
            side = f.with_suffix("")
            if side.is_dir():
                import shutil
                shutil.rmtree(side, ignore_errors=True)
            n += 1
        except (OSError, ValueError) as e:
            log.warning("журнал %s не удалён: %s", f.name, e)
    return n


def _memory_touched(since: float, until: float) -> list[str]:
    """Файлы памяти и дневника, изменённые в период (их «забыть» не трогает)."""
    out = []
    for base in (config.MEMORY, config.DIARY):
        for p in sorted(base.rglob("*.md")) if base.is_dir() else []:
            try:
                if since <= p.stat().st_mtime <= until + 300:
                    out.append(str(p.relative_to(config.HOME)))
            except OSError:
                pass
    return out


class History:
    # ------------------------------------------------------------------ сон
    async def maybe_sleep(self, why: str) -> None:
        if config.DEV:
            log.info("сон пропущен: тестовый режим (%s)", why)
            return
        since = self.store.get("last_sleep") or self.store.get("born") or (time.time() - 86400)
        if self.sleeping or time.time() - since < 3 * 3600:
            return
        snapshot = self.store.diary_snapshot(since)
        position = {"last_sleep": snapshot["at"], "diary_position": snapshot["position"]}
        msgs = [m for m in snapshot["messages"] if m["role"] != "note"]
        if not msgs:
            self.store.set_many(position)
            log.info("сон: за день не было разговоров — дневник не нужен")
            return
        self.sleeping = True
        log.info("сон начался (%s)", why)
        self.ui.set_tray(busy=True)
        try:
            raw = self._day_raw(since, snapshot=snapshot)
            day = datetime.fromtimestamp(min(self.last_activity, time.time()))
            found = await asyncio.to_thread(memlint.lint)
            found += [f"манера: {s} — если это стало привычкой, поправь урок об этом или запиши"
                      for s in polish.day_stats([display_text(m["text"]) for m in msgs
                                                 if m["role"] == "heather"
                                                 and m.get("source") == "chat"])]
            lint = prompts.SLEEP_LINT.format(items="\n".join(
                f"   - {n}" for n in found[:25])) if found else ""
            task = prompts.SLEEP_TASK.format(date=f"{day:%Y-%m-%d}",
                                             since=prompts.human_time(since),
                                             until=prompts.human_time(self.last_activity),
                                             raw=raw, lint=lint.rstrip("\n"),
                                             budget=memlint.budget_text(),
                                             line_max=memlint.LINE_MAX)
            r = await claude.oneshot(task, model=config.MODEL_CHAT,
                                     system_prompt=prompts.chat_system(), tools=None,
                                     permission_mode="auto", with_mcp=True, role="sleep",
                                     timeout=30 * 60)
            self._note_oneshot("sleep", r)
            log.info("сон: %s", r["text"][:300])
            self.store.set_many(position)
            self.commit(f"сон {day:%Y-%m-%d}")
            # новый день — новая сессия разговора (память уже в файлах). Отметка лежит в базе,
            # а не в памяти процесса: раньше перезапуск демона её стирал, и сессия жила сутками
            self._mark_rotate("после сна")
            await asyncio.to_thread(self._backup_db)
            self.store.prune_events(time.time() - 30 * 86400)
        except claude.ClaudeError as e:
            log.error("сон не удался: %s", e)
        finally:
            self.sleeping = False
            self.ui.set_tray(busy=self.busy)

    # ------------------------------------------------------------------ смена сессии разговора
    # Каждая реплика перечитывает сессию целиком, поэтому сессия меняется: после сна, после
    # долгого молчания и когда разрослась (session_*_tokens). Чтобы разговор не терял нить,
    # перед сменой отдельным коротким вызовом пишется «записка себе» по переписке из базы —
    # новая сессия получает её и последние реплики.
    def _mark_rotate(self, why: str) -> None:
        if not self.store.get(ROTATE_KEY):
            self.store.set(ROTATE_KEY, why)
            log.info("сессию разговора пора сменить: %s", why)

    async def _session_tick(self) -> None:
        """Раз в 15 с (из пульса): не пора ли сменить сессию; готова ли записка-передача."""
        if self.turn_lock.locked() or self.sleeping or not self.store.get("session_id"):
            return
        if not self.store.get(ROTATE_KEY):
            last = self.store.last_message()
            started = float(self.store.get("session_started") or 0)
            if not last or last["ts"] <= started:
                return                               # в этой сессии ещё ничего не было
            quiet = time.time() - last["ts"]
            ctx = self.session_ctx
            soft = int(self.prefs.get("session_soft_tokens", 150_000))
            hard = int(self.prefs.get("session_hard_tokens", 250_000))
            if ctx >= 2 * hard or (ctx >= hard and quiet >= 120) or (ctx >= soft and quiet >= 600):
                self._mark_rotate(f"контекст {ctx // 1000} тыс. токенов")
            elif quiet >= float(self.prefs.get("session_idle_hours", 4)) * 3600:
                self._mark_rotate(f"молчали {_ago(quiet)}")
            else:
                return
        await self._ensure_handoff()

    def _handoff_raw(self) -> tuple[str, float, float]:
        """Переписка текущей сессии для записки: (текст, с какого времени, по какое)."""
        started = float(self.store.get("session_started") or 0)
        lines, first, last = [], 0.0, 0.0
        for m in session_activity.dialogue(self.store, before_id=self.turn_practical_message, limit=160):
            if m["ts"] < started:
                continue
            who = "Я" if m["role"] != "user" else "Хозяин"
            t = display_text(m["text"]) if m["role"] == "heather" else str(m["text"] or "")
            t = re.sub(r"\s+", " ", t).strip()
            if m.get("attachments"):
                t += " " + " ".join("[файл]" for _ in m["attachments"])
            if not t.strip():
                continue
            first = first or m["ts"]
            last = m["ts"]
            lines.append(f"{datetime.fromtimestamp(m['ts']):%d.%m %H:%M} {who}: {t[:700]}")
        if len(lines) < 4:
            return "", first, last
        return "\n".join(lines)[-32000:], first, last

    async def _ensure_handoff(self) -> None:
        """Записка-передача для текущей сессии (один раз на сессию; при сбое — без записки)."""
        if self._handoff_lock is None:
            self._handoff_lock = asyncio.Lock()
        async with self._handoff_lock:
            sid = self.store.get("session_id")
            if not sid or (self.store.get(HANDOFF_KEY) or {}).get("sid") == sid:
                return
            revision = self._forget_revision
            raw, first, last = self._handoff_raw()
            # в этой сессии почти не говорили — прежняя записка ещё про то же, несём её дальше
            prev = self.store.get(HANDOFF_KEY) or {}
            keep = time.time() - float(prev.get("ts") or 0) < HANDOFF_FRESH_SEC
            text = str(prev.get("text") or "") if keep and not raw else ""
            if raw:
                try:
                    r = await claude.oneshot(
                        prompts.HANDOFF_TASK.format(raw=raw, since=prompts.human_time(first),
                                                    until=prompts.human_time(last)),
                        model=config.MODEL_CHAT, system_prompt=prompts.handoff_system(),
                        tools="", timeout=120, role="handoff",
                        extra_settings=claude.no_memory_settings())
                    self._note_oneshot("handoff", r)
                    text = r["text"].strip()[:2500]
                    log.info("записка-передача готова (%d знаков)", len(text))
                except claude.ClaudeError as e:
                    log.warning("записка-передача не получилась: %s", e)
            if revision != self._forget_revision or self.store.get("session_id") != sid:
                return
            self.store.set(HANDOFF_KEY, {"sid": sid, "text": text, "ts": time.time() if raw
                                         else float(prev.get("ts") or time.time())})

    async def _rotate_if_needed(self) -> None:
        """Зовётся только вне её реплики (в начале run_turn или когда замок свободен)."""
        why = self.store.get(ROTATE_KEY)
        if why:
            try:
                await asyncio.wait_for(self._ensure_handoff(), 150)
            except Exception as e:  # noqa: BLE001 — без записки, но сессию сменить
                log.warning("смена сессии без записки: %r", e)
            self.store.set(ROTATE_KEY, None)
            self.restart_chat = True
            self.store.set("session_id", None)
            self.session_ctx = 0
            self.store.set("session_ctx", 0)
            self._push_usage()
            log.info("новая сессия разговора (%s)", why)
        if self.restart_chat:
            self.restart_chat = False
            chat, self.chat = self.chat, None
            if chat:
                await chat.stop()

    def _day_raw(self, since: float, limit: int | None = None, *, snapshot=None) -> str:
        """Переписка и события дня для сна. Длинный день не теряет утро: сначала реплики
        ужимаются (1500 → 600 → 300 знаков), и только потом отрезается начало."""
        limit = limit or DAY_RAW_CHARS
        rejected = set(self.store.get(REJECTED_IDS_KEY) or [])
        messages = snapshot["messages"] if snapshot is not None else self.store.messages_since(since)
        events = snapshot["events"] if snapshot is not None else self.store.events_since(since, limit=300)
        msgs = [m for m in messages if m["id"] not in rejected]
        evs = [e for e in events if e["kind"] != "triage"]
        text = ""
        for cut in (1500, 600, 300):
            out = ["## Переписка"]
            for m in msgs:
                who = {"user": "Хозяин", "heather": "Я", "note": "Служебное"}.get(m["role"], m["role"])
                t = display_text(m["text"]) if m["role"] == "heather" else m["text"]
                atts = "".join(f" [вложение: {a.get('name')}]" for a in m.get("attachments", []))
                react = {1: " 👍", -1: " 👎"}.get(m.get("reaction", 0), "")
                src = {"initiative": " (я написала первой)",
                       "followup": " (дописала сама после паузы)",
                       autorun.SOURCE: " (авторежим, мини-лог)"}.get(m.get("source"), "")
                out.append(f"{datetime.fromtimestamp(m['ts']):%H:%M} {who}{src}: "
                           f"{t[:cut]}{atts}{react}")
            out.append("\n## События")
            for e in evs:
                out.append(f"{datetime.fromtimestamp(e['ts']):%H:%M} {_event_text(e)}")
            text = "\n".join(out)
            if len(text) <= limit:
                return text
        return text[-limit:]

    # ------------------------------------------------------------------ забыть период
    async def forget(self, since: float, until: float, dry: bool = False,
                     logs: bool = True) -> dict:
        """Стереть разговор за период: из базы (окно, телефон, «недавняя переписка»), из памяти
        пробуждений, присланные в это время файлы и — если logs — дословные журналы сессий
        Claude Code, где он шёл. Разговор продолжается в новой сессии. Всё остальное (день
        рождения, настройки, реакции и переписка вне периода) остаётся."""
        if not until > since:
            return {"ok": False, "result": "конец периода должен быть позже начала"}
        span = (f"{datetime.fromtimestamp(since):%d.%m %H:%M} — "
                f"{datetime.fromtimestamp(until):%d.%m %H:%M}")
        doomed = self.store.messages_between(since, until)
        if dry:
            return {"ok": True, "count": len(doomed),
                    "result": f"За период {span}: {len(doomed)} сообщений."}
        if self.turn_lock.locked():
            return {"ok": False, "result": "она сейчас отвечает — повтори через минуту"}
        async with self.turn_lock:
            files = []
            for m in doomed:
                for a in m.get("attachments") or []:
                    p = self._in_media(a.get("path")) if isinstance(a, dict) else None
                    if p is not None:
                        files.append(p)
            self._forget_revision += 1
            res = self.store.delete_range(since, until)
            gone = {m["id"] for m in doomed}
            for key in (RECOVERY_IDS_KEY, REJECTED_IDS_KEY):
                if saved := self.store.get(key):
                    self.store.set(key, [mid for mid in saved if mid not in gone])
            retained = {self._in_media(path) for path in self.store.attachment_paths()} if files else set()
            gone_files = 0
            for p in set(files) - retained:
                try:
                    p.unlink()
                    gone_files += 1
                except OSError:
                    pass
            if any(m.get("reaction") for m in doomed):
                await asyncio.to_thread(samples.rebuild, self.store)
            if self.memory is not None:
                self.memory.forget(since, until)
                if self.memory_next is not None:
                    self.memory_next.invalidate()
                self.ui.push({"type": "memory_reset"})
            self.store.set(WAKES_KEY, [w for w in self._wakes()
                                       if not since <= float(w.get("ts") or 0) <= until])
            if float((self.store.get(HANDOFF_KEY) or {}).get("ts") or 0) >= since:
                self.store.set(HANDOFF_KEY, None)      # записка могла пересказывать стёртое
            self.recent.clear()
            self.autorun.forget(since, until, doomed)
            # нынешнюю сессию меняем (и её журнал стираем), только если она застала этот период:
            # давний вечер не повод обрывать сегодняшний разговор
            sid = self.store.get("session_id")
            if sid and float(self.store.get("session_started") or 0) <= until:
                self.store.set(ROTATE_KEY, None)
                self.store.set("session_id", None)
                self.session_ctx = 0
                self.store.set("session_ctx", 0)
                self._push_usage()
                chat, self.chat = self.chat, None
                if chat:
                    await chat.stop()
            else:
                sid = None
            gone_logs = await asyncio.to_thread(_forget_logs, since, until, sid) if logs else 0
            await asyncio.to_thread(self.store.compact)
            await asyncio.to_thread(self._backup_db, True)   # старые копии помнят стёртое
        self._send_init()
        if self.phone is not None:
            self.phone.broadcast(self._phone_init())
        touched = _memory_touched(since, until)
        log.info("забыто: период %s, сообщений %d, событий %d, файлов %d, журналов %d", span,
                 res["messages"], res["events"], gone_files, gone_logs)
        lines = [f"Стёрто за {span}: сообщений {res['messages']}, событий {res['events']}, "
                 f"присланных файлов {gone_files}"
                 + (f", журналов сессий Claude Code {gone_logs}." if logs else
                    "; журналы сессий Claude Code оставлены."),
                 "Следующая реплика начнёт новую сессию: этого разговора в ней не будет." if sid
                 else "Нынешняя сессия разговора началась позже этого периода — она продолжается."]
        if touched:
            lines.append("В это время менялись её файлы памяти: " + ", ".join(touched)
                         + ". Их команда не трогает — посмотри сам: git -C heather diff")
        return {"ok": True, "result": "\n".join(lines)}

    def _backup_db(self, fresh: bool = False) -> None:
        """Копия базы на сегодня, хранится BACKUPS_KEEP последних. fresh — выбросить старые."""
        if config.DEV or getattr(self.store, "backup", None) is None:
            return
        with _BACKUP_LOCK:
            self._write_backup(fresh)

    def _write_backup(self, fresh):
        folder = config.STATE / "backups"
        if fresh and folder.exists():
            for old in folder.glob("heather-*.db"):
                old.unlink(missing_ok=True)
        self.store.backup(folder / f"heather-{datetime.now():%Y%m%d}.db")
        for old in sorted(folder.glob("heather-*.db"))[:-BACKUPS_KEEP]:
            old.unlink(missing_ok=True)
