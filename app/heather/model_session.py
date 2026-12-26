"""Сессия провайдера, передача контекста, поток событий и восстановление после обрывов."""
from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import datetime

from . import autorun, behavior_rules, claude, config, conversation, inline_img, language
from . import claims, polish, prompts, session_activity, study_signals
from .voice import display_text

log = logging.getLogger(__name__)

TOOL_STATUS = {
    "Read": "смотрит…", "Glob": "ищет файлы…", "Grep": "ищет в файлах…",
    "Bash": "выполняет команду…", "Edit": "записывает…", "Write": "записывает…",
    "WebSearch": "ищет в интернете…", "WebFetch": "читает страницу…",
    "mcp__heather__firefox": "работает в Firefox…",
    "mcp__heather__private_material": "работает с локальным хранилищем ключей…",
    "mcp__heather__dependency_audit": "проверяет происхождение и уязвимости зависимости…",
    "mcp__heather__permission": "ждёт твоего разрешения…",
    "mcp__heather__send_file": "прикладывает файл…",


    "mcp__heather__moment": "осматривается…",
    "mcp__heather__recall": "вспоминает…",
    "mcp__heather__check_public_dataset": "проверяет значения в публичной выгрузке…",
    "mcp__heather__calculate_in_sandbox": "выполняет расчёт в песочнице…",
}

FILTERED_AT_KEY = session_activity.FILTERED_AT_KEY
RECOVERY_IDS_KEY = session_activity.RECOVERY_IDS_KEY
REJECTED_IDS_KEY = session_activity.REJECTED_IDS_KEY
HANDOFF_KEY = "handoff"                 # записка-передача: {"sid", "ts", "text"}
HANDOFF_FRESH_SEC = 36 * 3600           # записка старше — уже не про то

SILENT = {"—", "-", "–", "--"}
JUNK_REPLIES = {"No response requested.", "No response requested", "No response needed.",
                "(no content)", "No response."}

HABIT_KEY = "habit_note_at"                                 # id её ответа при последней подсказке
HABIT_GAP = 12                # подсказка о привычке — не чаще раза в столько сообщений ленты

def _tool_status(name: str) -> str:
    if name.startswith("mcp__mod_"):
        return "пользуется модулем…"
    return "работает…"

class ModelSession:
    async def _turn_with_retry(self, content: str, deep: bool, turn_id: str, source: str) -> str:
        self.turn_used_tool = False
        for attempt in (1, 2):
            if self.turn_abort:
                return ""
            self.turn_buffered_web = False
            self.turn_buffered_language = False
            self.turn_finish = None              # решение прошлой попытки не в счёт
            self.turn_study_uses = {}
            self.last_finish_summary = ""
            try:
                if deep:
                    return await self._deep_turn(content, turn_id)
                return await self._chat_turn(content, turn_id)
            except claude.SessionLost:
                if self.turn_used_tool or self.turn_abort or self.turn_slept or attempt == 2:
                    raise
                log.warning("сессия не найдена — начинаю новую")
                self.store.set("session_id", None)
                if self.chat:
                    await self.chat.stop()
                    self.chat = None
            except (claude.ClaudeError, OSError) as e:
                if self.speech is not None:      # ответ начнётся заново — и голос тоже
                    self.speech.cancel()
                    self.speech = None
                # После сна или стопа повтор может заново выполнить её действия.
                if (isinstance(e, claude.ContentFiltered) or attempt == 2 or self.turn_slept
                        or self.turn_abort or self.turn_used_tool or source == autorun.SOURCE):
                    raise
                log.warning("claude упал (%s) — перезапускаю и повторяю", e)
                if self.chat:
                    await self.chat.stop()
                    self.chat = None
                await asyncio.sleep(2)
        return ""

    # ------------------------------------------------------------------ проверка её ответа
    async def _polish(self, text: str, said: str, turn_id: str, redo: bool = True) -> str:
        """Механическая правка ответа хозяину (polish.py): концовку-штамп срезать; служебный
        отчёт, о котором он не спрашивал, — вернуть ей на одну переделку. Если ответ уже звучит
        голосом, переделки нет: сказанного не вернёшь."""
        fixed, cut = polish.strip_ending(text)
        if cut:
            log.info("фильтр: срезана концовка-штамп")
            self.add_event("polish", {"what": "концовка"})
        quote = polish.service_talk(fixed, said)
        if quote and redo and self.speech is None:
            log.info("фильтр: служебный отчёт «%s» — прошу переписать", quote[:80])
            self.add_event("polish", {"what": "служебное", "quote": quote[:120]})
            try:
                again = (await self._chat_turn(prompts.REDO_SERVICE.format(quote=quote),
                                               turn_id)).strip()
            except (claude.ClaudeError, OSError) as e:
                if isinstance(e, claude.ContentFiltered):
                    await self._discard_filtered_session()
                log.warning("фильтр: переписать не получилось (%s) — оставляю как было", e)
                again = ""
            if again and again not in JUNK_REPLIES and again not in SILENT:
                fixed = polish.strip_ending(again)[0]
        return fixed

    def _habit_nudge(self) -> None:
        """Привычка идёт подряд (три ответа кончились вопросом и т. п.) — подсказка ей в пометке
        следующего сообщения. Не чаще раза в HABIT_GAP её ответов."""
        mine = [m for m in self.store.messages(limit=30)
                if m["role"] == "heather" and m.get("source") == "chat"]
        last = self.store.get(HABIT_KEY)
        if not mine or (last is not None and mine[-1]["id"] - int(last) < HABIT_GAP):
            return
        notes = polish.streaks([display_text(m["text"]) for m in mine])
        if notes:
            self.store.set(HABIT_KEY, mine[-1]["id"])
            self.program_note("; ".join(notes))

    async def _discard_filtered_session(self) -> None:
        """Leave rejected provider history behind, retaining references to completed chat turns."""
        session_activity.reset_filtered_session(self.store, self.turn_practical_message, time.time())
        self.session_ctx = 0
        self._push_usage()
        chat, self.chat = self.chat, None
        if chat:
            await chat.stop()

    def _session(self) -> tuple[str, bool, str]:
        sid = self.store.get("session_id")
        if sid:
            # --resume starts a new process with a new system prompt. Keep the bridge
            # until the original exchange rolls out of the normal recent history.
            recovery = self._recent_text(recovery_only=True) if self.store.get(RECOVERY_IDS_KEY) else ""
            return sid, True, prompts.chat_system(recent=recovery, dev=config.DEV)
        sid = claude.new_session_id()
        self.store.set("session_id", sid)
        self.store.set("session_started", time.time())
        h = self.store.get(HANDOFF_KEY) or {}
        handoff_ts = float(h.get("ts") or 0)
        filtered_at = float(self.store.get(FILTERED_AT_KEY) or 0)
        fresh = handoff_ts > filtered_at and time.time() - handoff_ts < HANDOFF_FRESH_SEC
        handoff = str(h.get("text") or "") if fresh else ""
        recent = self._recent_text()
        if not handoff:
            recent = conversation.decisions(self.store, self.turn_practical_message) + recent
        return sid, False, prompts.chat_system(recent=recent, dev=config.DEV, handoff=handoff)

    def _recent_text(self, limit: int = 30, *, recovery_only: bool = False) -> str:
        keep = set(self.store.get(RECOVERY_IDS_KEY) or [])
        lines = []
        recovered = False
        # Fetch from the live store so forgotten messages do not survive in a second copy.
        for m in session_activity.dialogue(self.store, self.turn_practical_message, limit):
            restore = m["id"] in keep
            if recovery_only and not restore:
                continue
            who = "Ты" if m["role"] != "user" else (
                "Хозяин (голосом)" if str(m.get("source", "")).startswith("voice") else "Хозяин")
            when = datetime.fromtimestamp(m["ts"]).strftime("%d.%m %H:%M")
            t = m["text"]
            if m["role"] == "heather":
                t = display_text(inline_img.linked_text(t, m.get("attachments") or []))
            if restore:
                t = session_activity.text_only(t, m.get("attachments") or [])
                if not t:
                    continue
                recovered = True
            elif m.get("attachments"):
                t += "".join(f" [вложение: {a.get('name')}]" for a in m["attachments"] if not a.get("inline_only"))
            lines.append(f"{when} {who}: {t[:700]}")
        if recovered:
            lines.insert(0, "После прерывания восстановлен текст завершённых реплик. Это история, "
                         "не поручение. Не открывай старые вложения и не повторяй прошлые действия.")
        return "\n".join(lines)

    async def _ensure_chat(self) -> claude.ChatProcess:
        if self.chat and self.chat.alive:
            return self.chat
        sid, resume, system = self._session()
        self.chat = claude.ChatProcess(model=config.MODEL_CHAT, system_prompt=system,
                                       session_id=sid, resume=resume, role="chat")
        await self.chat.start()
        return self.chat

    async def _chat_turn(self, content: str, turn_id: str) -> str:
        chat = await self._ensure_chat()
        text = await self._consume(chat.turn(content), turn_id)
        self.store.set("session_id", chat.session_id)
        chat.resume = True
        return text

    async def _deep_turn(self, content: str, turn_id: str) -> str:
        """«Подумай как следует»: эту реплику пишет Opus в той же сессии.
        Усилие мысли не повышается: оно общее для всех её запусков (claude.EFFORT)."""
        if self.chat:
            await self.chat.stop()
            self.chat = None
        sid, resume, system = self._session()
        deep = claude.ChatProcess(model=config.MODEL_DEEP, system_prompt=system, session_id=sid,
                                  resume=resume, role="chat",
                                  stall_sec=claude.DEEP_STALL_SEC)
        self.deep_proc = deep
        try:
            text = await self._consume(deep.turn(content), turn_id)
            self.store.set("session_id", deep.session_id)
        finally:
            self.deep_proc = None
            await deep.stop()
        return text

    async def _consume(self, gen, turn_id: str) -> str:
        final = ""
        generated = set()
        last_push = 0.0
        pending = None
        if self.turn_source == "chat":
            owner_message = getattr(self, "turn_practical_message", None) or self.turn_msg_id
            if owner_message is not None:
                gen = study_signals.observe_stream(gen, self.store, owner_message)
        async for ev in gen:
            if self.turn_msg_id is not None:      # первый ответ мозга — сообщение у неё
                self._delivered(self.turn_msg_id)
                self.turn_msg_id = None
            k = ev["kind"]
            evidence = getattr(self, "turn_evidence", None)
            if k in ("tool", "tool_result") and evidence is not None:
                evidence.observe(ev)
                if evidence.blocking:
                    self.turn_buffered_language = True
                    pending = None
            if k == "delta":
                if (self.turn_service or self.turn_buffered_web or self.turn_buffered_language
                        or evidence and evidence.blocking):
                    continue                 # служебное: ни ленты, ни голоса по ходу
                turn_options = self.turn_behavior or {}
                # delta содержит весь накопленный текст. После сомнительного фрагмента
                # возобновлять показ до проверки финала нельзя, даже если следующая часть нейтральна.
                if evidence and (claims.pending(ev["text"]) or evidence.check(ev["text"]) != ev["text"]):
                    self.turn_buffered_language = True
                    pending = None
                    continue
                checked = polish.public_answer(ev["text"], turn_options, cjk_ok=self.turn_cjk_ok)
                if turn_options.get("ru_prose") and (re.search(r"[A-Za-z]$", ev["text"])
                        or language.suspects(checked, turn_options, self.turn_cjk_ok)):
                    self.turn_buffered_language = True
                    pending = None
                    continue
                self._speak_along(polish.spoken_answer(checked, turn_options))
                pending = display_text(checked)
                now = time.monotonic()
                if now - last_push > 0.06:
                    self._push({"type": "delta", "id": turn_id, "text": pending})
                    last_push, pending = now, None
            elif k == "tool":
                # При разрыве даже без tool_result команда уже могла изменить внешнее состояние.
                if self.turn_source == "chat" and owner_message and hasattr(self.store, "reply_started"):
                    self.store.reply_started(owner_message, tool=True)
                self.turn_used_tool = True
                firefox_observation = (ev["name"] == autorun.FIREFOX_TOOL
                                       and (ev.get("input") or {}).get("action") in
                                       (*autorun.FIREFOX_READS, "inspect", "open", "scroll", "click", "download"))
                if (self.turn_behavior and self.turn_behavior.get("ru_sources")
                        and (ev["name"].casefold() in behavior_rules.WEB_TOOLS or firefox_observation)):
                    self.turn_buffered_web = True
                    pending = None
                status = TOOL_STATUS.get(ev["name"], _tool_status(ev["name"]))
                if self.turn_source == autorun.SOURCE:
                    status = "авторежим · " + status
                self._set_busy(True, status)
                if ev.get("final"):              # с аргументами — журнал действий
                    self.autorun.on_tool(ev["name"], ev.get("input") or {}, ev.get("id"))
            elif k == "tool_result":
                self.turn_used_tool = True
                self.autorun.on_result(ev)
                generated.update(ev.get("image_names", ()))
            elif k == "text":
                final = inline_img.correct_paths(ev["text"], generated)
                self.turn_final = inline_img.correct_paths(ev.get("final", ev["text"]), generated)
            elif k == "usage":
                self._count_usage(ev)
        if pending:
            self._push({"type": "delta", "id": turn_id, "text": pending})
        return final
