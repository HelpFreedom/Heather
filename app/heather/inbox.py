"""Получение реплик, восстановление очереди и локальные команды владельца."""
from __future__ import annotations

import logging
from datetime import datetime

from . import autorun, behavior_rules, intent, media, prompts, reminders, session_activity, study

log = logging.getLogger(__name__)


class Inbox:
    def _local_reply(self, mid, text):
        note = self.store.add_message("note", text, reply_to=mid)
        self._push({"type": "message", "message": self._ui_msg(note)})

    async def _resume_queue(self) -> None:
        """Подхватить только не начатые до перезапуска реплики. Запрос, ушедший
        модели, уже мог привести к действию, даже если не пришло ни одного события."""
        timers = getattr(self, "_timer_backlog", None)
        if timers is None:
            timers = self.store.pending_timers() if hasattr(self.store, "pending_timers") else []
        try:
            if any(item["stage"] != "queued" for item in self._backlog):
                # Старый процесс мог оставить незавершённый вызов в истории провайдера.
                self.store.set_many({"session_id": None, "session_ctx": 0})
                self.session_ctx = 0
                self._push_usage()
            for item in self._backlog:
                mid = item["message_id"]
                msg = self.store.message(mid)
                if not msg or self.stopping:
                    continue
                when = datetime.fromtimestamp(msg["ts"]).strftime("%d.%m %H:%M")
                reason = ""
                if item["stage"] != "queued":
                    reason = ("Ответ прервался. Действия могли выполниться, поэтому я не стала повторять запрос. "
                              "Напиши, если нужно продолжить.")
                elif mid in session_activity.rejected_ids(self.store):
                    reason = "Провайдер отклонил сообщение. Повторно его не отправляла."
                elif any(not isinstance(a, dict) or not self._in_media(a.get("path")) for a in msg["attachments"]):
                    reason = "Вложение уже недоступно. Запрос без него не отправляла."
                if reason:
                    note = self.store.add_message("note", f"Сообщение от {when}. {reason}", reply_to=mid)
                    self._push({"type": "message", "message": self._ui_msg(note)})
                    continue
                dev = item["device"]
                if dev:
                    self.phone_dev = dev
                try:
                    await self.user_message(msg["text"], msg["attachments"],
                        via="voice" if msg["source"].startswith("voice") else "text",
                        unsure=msg["source"] == "voice_unsure", phone=bool(dev), stored=msg, recovering=True)
                except Exception as exc:
                    log.error("Не обработана реплика %d после перезапуска (%s)", mid, type(exc).__name__)
                    note = self.store.add_message("note", f"Не удалось продолжить ответ на сообщение от {when}. "
                                                  "Проверь результат перед повтором.", reply_to=mid)
                    self._push({"type": "message", "message": self._ui_msg(note)})
        finally:
            self._backlog = []
            self._recovered.set()
        self._timer_backlog = []
        pending = []
        for key, body, stage in timers:
            if stage == "running":
                self._interrupted_timer(key, body)
            else:
                pending.append((key, body, stage == "retry"))
        if pending and not self.stopping:
            await self.duty("heather-timers", "", timers=pending)

    async def user_message(self, text: str, attachments: list[dict], via: str = "text",
                           unsure: bool = False, phone: bool = False, stored=None, *, recovering=False, quote=None) -> None:
        # Подбор памяти может уступить цикл до захвата turn_lock. В это время Study тоже ждёт.
        self._pending_owner_turns = getattr(self, "_pending_owner_turns", 0) + 1
        try:
            if stored is None and hasattr(self.store, "pending_replies"):
                atts = [a for a in attachments if isinstance(a, dict) and a.get("path")]
                if not text.strip() and not atts:
                    return
                source = ("voice_unsure" if unsure else "voice") if via == "voice" else "chat"
                stored = self.store.add_message("user", text.strip(), atts, source=source,
                                                queue_device=(self.phone_dev or "") if phone else "", quote=quote)
            if not recovering and getattr(self, "_recovered", None) is not None:
                dev = self.phone_dev if phone else None
                await self._recovered.wait()
                if dev:
                    self.phone_dev = dev
                if stored and not self.store.message(stored["id"]):
                    return
            await self._user_message(text, attachments, via, unsure, phone, stored)
            if stored and hasattr(self.store, "reply_finished"):
                self.store.reply_finished(stored["id"])
        finally:
            self._pending_owner_turns -= 1

    async def _user_message(self, text: str, attachments: list[dict], via: str = "text",
                           unsure: bool = False, phone: bool = False, stored=None) -> None:
        """via="voice" — сказано голосом (транскрипт Whisper): в чате с 🎙, у неё в пометке
        «голосом» (и «неуверенно»), её голос не обрывается — он и так ждёт конца реплики."""
        text = text.strip()
        atts = [a for a in attachments if isinstance(a, dict) and a.get("path")]
        if not text and not atts:
            return
        if self.autorun.jobs.clarification and (atts or unsure or not intent.choice(text)):
            self.autorun.jobs.clarification = None
        voice = via == "voice"
        if not voice:
            self.voice.stop()
        if phone:
            await self._select_phone(voice=voice)
        else:
            self._at_pc()
        self.touch_activity()
        self.followup.on_user()
        # «стоп» в чате — проверяет код, не она: петля останавливается сразу, идущий шаг обрывается
        direct_text = via == "text" and not atts
        direct_stop = direct_text or (voice and not unsure and not atts)
        stop_command = autorun.STUDY_STOP.fullmatch(text) if direct_stop else None
        stop_word = autorun.is_stop(text)
        target = stop_command[1].casefold() if stop_command else ""
        stop_auto = self.autorun.on and (stop_word or target == "авторежим"
                                        or target == "самообучение" and self.autorun.managed_study() is not None)
        stop_study = ((stop_word or target == "самообучение") and self.study is not None and self.study.enabled())
        topic = autorun.study_topic(text) if direct_text else ""
        if stored and hasattr(self.store, "reply_started") and (
            stop_auto or stop_study or topic or (direct_text and (
                self.study is not None and study.OWNER_ADVICE.match(text)
                or self.behavior is not None and behavior_rules.owner_command(text)
            ))
        ):
            self.store.reply_started(stored["id"])
        if stop_auto:
            self.autorun.disable("стоп в чате")
        if stop_study:
            self.study.disable()
        source = ("voice_unsure" if unsure else "voice") if voice else "chat"
        msg = stored or self.store.add_message("user", text, atts, source=source)
        self._push({"type": "message", "message": self._ui_msg(msg)})
        self.mark_read()
        if stop_command or ((stop_auto or stop_study) and autorun.is_pure_stop(text)):
            self._delivered(msg["id"])
            if stop_auto:
                self._note("Авторежим остановлен.")
            if stop_study:
                self._note("Самообучение на паузе. Прогресс сохранён.")
            if not stop_auto and not stop_study:
                self._note("Самообучение уже остановлено." if target == "самообучение"
                           else "Авторежим уже выключен.")
            return
        if direct_stop and (reply := reminders.command(self, msg)):
            self._delivered(msg["id"])
            self._local_reply(msg["id"], reply)
            return
        if topic:
            note = self.autorun.start_study(topic)
            self._delivered(msg["id"])
            self.publish_auto_log(note, owner_message_id=msg["id"])
            return
        if direct_text and self.study is not None:
            advice = self.study.owner_advice(text)
            if advice is not None:
                self._delivered(msg["id"])
                self.publish_auto_log(advice, owner_message_id=msg["id"])
                return
        if self.behavior is not None and direct_text:
            try:
                outcome = self.behavior.owner_message(text)
            except (OSError, ValueError):
                self._delivered(msg["id"])
                self._note("Не удалось записать правило. Проверь состояние реестра правил.")
                return
            if outcome:
                _, note = outcome
                self._delivered(msg["id"])
                self._note(note)
                return
        receipt = self.autorun.jobs.receive(text, msg["id"], eligible=not atts and not unsure)
        if receipt:
            self._delivered(msg["id"])
            self._local_reply(msg["id"], receipt)
            return
        active_study = self.autorun.managed_study()
        if active_study is None and self.study and self.study.background_active():
            active_study = self.study
        if active_study and text and not unsure and not atts:
            active_study.queue_owner_messages([msg["id"]])
        self.autorun.on_user(text, msg["id"])
        deep = any(p in text.lower() for p in self.prefs.get("deep_phrases", []))
        extra = ("распознано неуверенно — возможны ослышки, переспроси, если смысл неясен"
                 if voice and unsure else "")
        lead = ", ".join(x for x in ("голосом" if voice else "", "с телефона" if phone else "") if x)
        self._habit_nudge()
        body = [self._header(extra, lead=lead)]
        if active_study:
            body.append(active_study.chat_progress())
        if deep:
            body.append(prompts.DEEP_PHRASE_NOTE)
        memory_at = None
        if text and (self.memory is not None or self.study is not None):
            memory_at = (len("\n".join(body)) + 1, text)
        else:
            body.extend(await self._relevant_memory(text))
        if text:
            body.append(text)
        body += [media.describe(a) for a in atts]
        if memory_at is None:
            await self.run_turn("\n".join(body), source="chat", deep=deep, msg_id=msg["id"])
        else:
            await self.run_turn("\n".join(body), source="chat", deep=deep, msg_id=msg["id"],
                                memory_at=memory_at)
