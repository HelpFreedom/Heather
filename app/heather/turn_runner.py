"""Один ход под общей блокировкой, от подбора контекста до публикации результата."""
from __future__ import annotations

import asyncio
import logging
import re
import uuid

from . import autorun, claude, decisions, inline_img, language, modules, outcomes
from . import polish, session_activity, tool_contracts, worklog
from .model_session import JUNK_REPLIES, SILENT
from .store import CONTACT_SOURCES

log = logging.getLogger("heather.brain.turn_runner")

OWNER_MARK = re.compile(r"^\s*(?:\*\*)?\s*хозяину\s*:\s*(?:\*\*)?\s*", re.I)


def _strip_mark(text: str) -> str:
    t = (text or "").strip()
    m = OWNER_MARK.match(t)
    t = t[m.end():].strip() if m else t
    return "" if t in SILENT else t


def service_reply(source: str, final: str) -> str:
    """Что из служебной реплики дойдёт до хозяина. final — только текст после последнего
    вызова инструмента (промежуточные «он на месте» не в счёт).
      «—», пустое или последняя строка «—» → ничего;
      дежурство (duty) → только итог, начинающийся с метки «Хозяину:» (метка срезается);
      нервная система → итог (её смысл — написать хозяину; метка, если есть, срезается)."""
    t = (final or "").strip()
    if not t:
        return ""
    lines = [ln.strip() for ln in t.splitlines() if ln.strip()]
    if not lines or lines[-1] in SILENT:
        return ""
    m = OWNER_MARK.match(t)
    if source == "duty":
        return t[m.end():].strip() if m else ""
    return t[m.end():].strip() if m else t


class TurnRunner:
    async def system_turn(self, text: str, source: str) -> str:
        """Возвращает то, что дошло до хозяина ("" — промолчала)."""
        parts = [self._header()]
        if source == autorun.SOURCE and self.autorun.task:
            if self.adaptive_memory():
                return await self.run_turn("\n".join([*parts, text]), source=source,
                                           memory_at=(len(parts[0]) + 1, self.autorun.task))
            parts.extend(await self._relevant_memory(self.autorun.task, chat=False))
        return await self.run_turn("\n".join([*parts, text]), source=source)

    async def run_turn(self, content: str, source: str, deep: bool = False,
                       msg_id: int | None = None, memory_at: tuple[int, str] | None = None, *, timer_keys=()) -> str:
        """Одна её реплика. source: chat | initiative | duty | auto. Возвращает текст.
        msg_id — сообщение хозяина: как только она его получила, у него ставится отметка."""
        try:
            if timer_keys:
                return await self._run_turn(content, source, deep, msg_id, timer_keys=timer_keys)
            if memory_at is None:
                return await self._run_turn(content, source, deep, msg_id)
            return await self._run_turn(content, source, deep, msg_id, memory_at=memory_at)
        finally:
            if source == autorun.SOURCE or source in ("chat", "deep"):
                # шаг авторежима кончился как угодно (в том числе оборвался) — разбор всегда;
                # его ответ хозяину — новая пауза (даже если она промолчала)
                self.autorun.after_turn(source)

    async def _run_turn(self, content: str, source: str, deep: bool = False,
                        msg_id: int | None = None, memory_at: tuple[int, str] | None = None, *, timer_keys=()) -> str:
        async with self.turn_lock:
            # Пока ждали окончания другой реплики, она могла занять последнее место.
            if source in CONTACT_SOURCES and self.contact_limit_reached():
                return ""
            if source == autorun.SOURCE and (not self.autorun.on or self.autorun.interrupted):
                # ждала очереди за другой репликой, а авторежим за это время выключили
                # (или пришло его сообщение): шаг не начинаем — сразу дорога его реплике
                return ""
            if msg_id is not None and self.store.message(msg_id) is None:
                return ""
            if memory_at is not None:
                offset, query = memory_at
                if source == "chat":
                    records = await self._relevant_memory(query)
                else:
                    records = await self._relevant_memory(query, chat=False)
                if records:
                    content = content[:offset] + "\n".join(records) + "\n" + content[offset:]
                if source == autorun.SOURCE and (not self.autorun.on or self.autorun.interrupted):
                    return ""
            if msg_id is not None and self.store.message(msg_id) is None:
                return ""   # владелец удалил реплику во время подбора памяти
            self.turn_msg_id = msg_id
            content, plan, selected = self._turn_context(content, source, msg_id)
            self.hush_turn = False
            self.turn_abort = False
            status = "думает…" if not deep else "думает как следует…"
            self._set_busy(True, "авторежим: " + status if source == autorun.SOURCE else status)
            self.turn_source = source
            try:
                await self._rotate_if_needed()
                if self.turn_abort or (source == autorun.SOURCE and
                                       (not self.autorun.on or self.autorun.interrupted)):
                    return ""
                turn_id, owner_mid = self._turn_setup(source, msg_id, plan)
                text, atts, chat_activity, activity_at = await self._model_answer(
                    content, source, deep, msg_id, turn_id, owner_mid)
            finally:
                self._set_busy(False, "рядом")
            text, atts = self._service_output(text, atts, source)
            text, atts = await self._checked_answer(text, atts, source, plan, owner_mid)
            silent = not text.strip()
            if (self.turn_buffered_web or self.turn_buffered_language) and self.speech is not None and not silent:
                # До поиска мог быть озвучен короткий анонс. Отдаём оставшийся проверенный текст
                # той же сессии речи, чтобы анонс не прозвучал повторно.
                self.speech.feed(polish.spoken_answer(text, self.turn_behavior or {}))
            speech, self.speech = self.speech, None
            if speech is not None:
                if silent:
                    speech.cancel()
                else:
                    speech.finish()          # досказать хвост; дальше играет само
            if silent and not atts:
                return ""
            extra = {}
            if timer_keys:
                extra["timer_keys"] = timer_keys
            if self.turn_study_uses and not self.turn_failed:
                extra["lesson_uses"] = self.turn_study_uses
            if source == "chat" and msg_id and hasattr(self.store, "reply_finished"):
                extra["reply_to"] = msg_id
                if selected and not self.turn_failed and hasattr(self.store, "work"):
                    extra["observation"] = selected[0]
            msg = self._publish_heather(text, atts, source=source, **extra)
            if not msg:
                return ""
            if source == autorun.SOURCE:
                self.autorun.jobs.result_id = msg.get("id")
            if chat_activity and not self.turn_failed and not self.turn_abort:
                self.store.set("session_activity_at", activity_at)
            if source == "chat":
                self.touch_activity()
            await self.present(msg, from_chat=(source == "chat"), spoken=speech is not None)
            if self.suspend_after_turn:
                self.suspend_after_turn = False
                self.followup.cancel("он отправил её спать")
                self.spawn(self._suspend_soon())
            else:
                self.followup.after_reply(source)
            return text

    def _turn_setup(self, source, msg_id, plan):
        self._turn_use = {}
        turn_id = uuid.uuid4().hex[:8]
        self.turn_atts = []
        # служебная реплика (дежурство, нервная система): её промежуточный текст
        # не показывается и не звучит — к хозяину может дойти только итог (service_reply)
        self.turn_service = source != "chat"
        self.turn_final = ""
        self.turn_finish = None              # finish_wake этой реплики (этап 3)
        self.turn_study_uses = {}
        self.turn_memory_depth = 0
        self.turn_auto_recall = None
        self.last_finish_summary = ""
        self.turn_failed = False
        self.turn_slept = False              # компьютер уснул посреди этой реплики
        self.suspend_after_turn = False
        # голос по ходу ответа: сессия начнётся с первой буквы; у служебных — после итога
        self.speech_wanted = (self.mode in ("voice", "walk", "both") and not self.recording
                              and not self.turn_service and not self._pc_quiet())
        self.speech = None
        self.turn_message_files = set()
        self.turn_practical_message = msg_id if source == "chat" else None
        self.turn_generation += 1
        self.browser_declined = False
        self.drawing_plan = plan
        owner_mid = self.autorun.jobs.active() if source == autorun.SOURCE else msg_id
        self.turn_evidence = outcomes.Evidence(getattr(self.store, "work", None), uuid.uuid4().hex, owner_mid,
                                               tool_contracts.catalog(modules.installed()))
        requested = self.autorun.task if source == autorun.SOURCE else (
            (self.store.message(msg_id) or {}).get("text", "") if msg_id and source == "chat" else "")
        self.decision = decisions.Decision(requested or "", plan, self.turn_evidence)
        return turn_id, owner_mid

    async def _model_answer(self, content, source, deep, msg_id, turn_id, owner_mid):
        text = ""
        try:
            chat_activity, activity_at = "", 0.0
            if source in ("chat", "deep", autorun.SOURCE):
                chat_activity, activity_at = session_activity.for_chat(self)
                content = chat_activity + content
            if source == "chat" and msg_id and hasattr(self.store, "reply_started"):
                self.store.reply_started(msg_id)
            text = await self._turn_with_retry(content, deep, turn_id, source)
            if source == "chat" and text.strip():
                # его последние реплики — чтобы отличить ответ на вопрос от отчёта
                said = "\n".join([m["text"] for m in self.store.messages(limit=12)
                                  if m["role"] == "user"][-2:])[-1500:]
                text = await self._polish(text, said, turn_id, redo=not deep and not self.turn_buffered_web)
        except Exception as e:  # noqa: BLE001 — любая поломка: записка вместо тишины
            self.turn_failed = True
            self.turn_final = ""
            if self.speech is not None:
                self.speech.cancel()
                self.speech = None
            if self.turn_abort:
                log.info("реплика (%s) оборвана: %s", source, e)
            else:
                log.error("ход не удался: %s", e, exc_info=not isinstance(e, claude.ClaudeError))
            if isinstance(e, claude.ContentFiltered):
                self.turn_atts = []
                self.turn_finish = None
                await self._discard_filtered_session()
                if source == autorun.SOURCE and owner_mid:
                    self.autorun.jobs.review_reason = "Провайдер отклонил шаг поручения"
            elif self.chat:
                await self.chat.stop()
                self.chat = None
            if source == "chat" and not self.turn_abort:
                if self.turn_slept:
                    message = "Мой ответ оборвался: компьютер уснул посреди него. Напиши, если нужно продолжить."
                elif isinstance(e, claude.ContentFiltered):
                    message = ("Провайдер применил фильтр содержимого (1301). "
                               "Переписка сохранена. Последнее сообщение целиком, включая текст "
                               "и вложения, исключено из нового контекста. Можешь продолжить разговор.")
                elif self.turn_used_tool:
                    message = ("Ответ оборвался после вызова инструмента. Действие могло выполниться. "
                               "Перед повтором проверь результат.")
                else:
                    message = ("Я не смогла ответить — связь с моим мозгом оборвалась. "
                               "Подробности в журнале (journalctl --user -u heather). Попробуй ещё раз.")
                done = {"reply_to": msg_id} if hasattr(self.store, "reply_finished") else {}
                note = self.store.add_message("note", message, **done)
                self._push({"type": "message", "message": self._ui_msg(note)})
        finally:
            self.turn_message_files = set()
            self.turn_practical_message = None
            self.drawing_plan = None
            self.turn_script_draft = b""
            if self.study is not None:
                self.study.chat_schema_snapshot = None
            atts, self.turn_atts = self.turn_atts or [], None
            self._flush_usage("deep" if deep else source)
            self._push({"type": "stream_end"})
        return text, atts, chat_activity, activity_at

    def _service_output(self, text, atts, source):
        if self.turn_abort:                # оборванный шаг авторежима ничего не показывает
            text = self.turn_final = ""
        if text.strip() in JUNK_REPLIES:
            log.info("ответ модели «%s» — не показываю", text.strip())
            text = ""
        if self.turn_service:
            fin = self.turn_finish
            if self.turn_abort:
                shown = ""
            elif fin is not None:
                # явный конец: доходит только message и только при silent=false
                shown = "" if fin["silent"] else _strip_mark(fin["message"])
                if not fin["silent"] and not shown:
                    shown = service_reply(source, self.turn_final)
                self.last_finish_summary = fin["summary"]
            else:
                shown = service_reply(source, self.turn_final)   # забыла вызвать — старая защита
            if shown != text.strip():
                log.info("служебная реплика (%s): хозяину %s; целиком: %r", source,
                         f"только итог {shown[:80]!r}" if shown else "ничего",
                         text[:300])
            text = shown
            if not text:
                atts = []                # молчание — и без вложений
        return text, atts

    async def _checked_answer(self, text, atts, source, plan, owner_mid):
        self.turn_evidence.remembered = self.turn_behavior_remembered
        self.turn_evidence.finish(waiting=plan.waiting)
        if self.turn_evidence.files:
            await asyncio.to_thread(self.turn_evidence.verify_files)
        checked = self.turn_evidence.check(text, waiting=bool(plan.waiting and owner_mid))
        if source == "chat" and not self.turn_abort and not self.turn_failed:
            checked = self.decision.series_result(checked)
        discrepancy = self.decision.discrepancy()
        if discrepancy:
            checked = discrepancy
        if source == autorun.SOURCE and owner_mid:
            if discrepancy:
                self.autorun.jobs.review_reason = discrepancy
            elif plan.waiting:
                self.autorun.jobs.review_reason = worklog.WAITING_IMAGE
                self.turn_evidence.track_delivery(self.autorun.task, plan, len(atts or []))
            elif self.turn_evidence.uncertain or (self.turn_evidence.failed_action
                    and self.autorun._pending and self.autorun._pending.get("done")):
                self.autorun.jobs.review_reason = "Результат действия не подтверждён полностью"
        if checked != text:
            self.turn_buffered_language = True
            if source == autorun.SOURCE and self.autorun.jobs.active() and self.autorun._pending:
                self.autorun._pending.update(done=False, next="Сверь неподтверждённые действия. Не повторяй их вслепую.")
            self.add_event("behavior_rule", {"stage": "before_publish", "rules": ["action_result"]})
            text = checked
        text = self._verified_output(text, source)
        spans = language.suspects(text, self.turn_behavior, self.turn_cjk_ok)
        if spans:
            self.turn_buffered_language = True
            self._set_busy(True, "уточняю формулировку…")
            try:
                text = await language.repair(text, spans, self._note_oneshot)
                self.add_event("behavior_rule", {"stage": "translation", "rules": ["ru_prose"]})
            finally:
                self._set_busy(False, "рядом")
            if self.turn_abort:
                text, atts = "", []
        if spans and not self.turn_abort:
            text = self.turn_evidence.check(text, waiting=bool(plan.waiting and owner_mid))
        series = (self.decision.series_files() if source == "chat" and not self.turn_abort
                  and not self.turn_failed and self.decision.show_series() else ())
        if atts or "[img:" in text.lower() or series:
            text, atts = await asyncio.to_thread(inline_img.prepare, text, atts, series=series)
            if self.turn_abort:
                text, atts = "", []
        return text, atts

    def abort_auto_turn(self) -> None:
        """Оборвать идущий шаг авторежима (стоп, его сообщение): процесс claude останавливается
        вместе с запущенной им командой, ожидающие кнопки «Разрешить» закрываются. Следующая
        реплика пойдёт в новом процессе с той же сессией. Только для хода с source="auto"."""
        if not (self.turn_lock.locked() and self.turn_source == autorun.SOURCE):
            return
        self._interrupt_work_turn()

    def _interrupt_work_turn(self) -> None:
        self.turn_abort = True
        for cid, c in list(self.cards.items()):
            if c["kind"] == "permission" and not c["future"].done():
                c["card"]["decided"] = "Остановлено"
                self._push({"type": "card", "card": c["card"]})
                c["future"].set_result(False)
        for proc in (self.chat, self.deep_proc):
            if proc is not None:
                proc.interrupt()
