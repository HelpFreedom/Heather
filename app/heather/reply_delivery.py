"""Проверка и доставка ответов на экраны и в речь."""
from __future__ import annotations

from . import reminders, autorun, behavior_rules, claims, inline_img, language, outcomes, polish, session_activity
from .devices import TALK
from .speech import letters
from .store import CONTACT_SOURCES
from .voice import display_text


class ReplyDelivery:
    def _speak_along(self, raw: str) -> None:
        """Голос по предложениям, пока ответ пишется (сырой текст — с тегами голоса)."""
        if not self.speech_wanted:
            return
        if self.speech is None:
            if letters(raw) == 0:
                return
            self.speech = self.voice.begin(queue=self.mode in TALK, remote=self._phone_voice())
            if self.speech is None:              # нет ключа
                self.speech_wanted = False
                return
        self.speech.feed(raw)

    def _set_busy(self, busy: bool, status: str) -> None:
        self.busy = busy
        self.activity_status = status
        self._push({"type": "status", "text": status, "busy": busy})
        self.ui.set_tray(busy=busy)

    # ------------------------------------------------------------------ показ её сообщений
    def _verified_output(self, text: str, source: str, *, in_turn: bool = True) -> str:
        options = self.turn_behavior
        if not in_turn:
            # Отдельный отчёт или подпись не могут ссылаться на подтверждения прошлого хода.
            text = claims.check(text, outcomes.Evidence())
            options = self.behavior.options() if self.behavior else None
        if not options:
            return text
        checked = polish.public_answer(text, options, cjk_ok=in_turn and self.turn_cjk_ok)
        if not in_turn and (spans := language.suspects(checked, options)):
            checked = language.fallback(checked, spans)
        if checked != text:
            applied = [key for key in behavior_rules.DEFAULTS if options.get(key)
                       and polish.public_answer(text, {key: True}, cjk_ok=in_turn and self.turn_cjk_ok) != text]
            self.add_event("behavior_rule", {"stage": "before_publish", "source": source, "rules": applied})
        if checked != text and not checked.strip(" \n\t.,…!?。！？"):
            return "У меня сбился язык, не получилось ответить по-русски." if source == "chat" else ""
        return checked

    def _publish_heather(self, text: str, attachments=None, *, source: str, **extra) -> dict:
        # За время ответа хозяин мог уменьшить предел в настройках.
        if source in CONTACT_SOURCES and self.contact_limit_reached():
            return {}
        msg = self.store.add_message("heather", text, attachments, source=source,
                                     unread=self.view != "chat", **extra)
        if not msg:
            return msg
        self._push({"type": "message", "message": self._ui_msg(msg)})
        if source in ("chat", "image_delivery", autorun.SOURCE) and any(
                a.get("mime", "").startswith("image/") for a in msg.get("attachments", [])):
            reminders.trigger(self, "image")
        return msg

    def publish_auto_log(self, text: str, *, owner_message_id: int | None = None) -> None:
        text = self._verified_output(inline_img.strip(text).strip(), autorun.SOURCE, in_turn=False)
        if not text:
            return
        if owner_message_id is not None:
            key = session_activity.OWNER_INPUT_KEY
            self.store.set(key, [*self.store.get(key, [])[-7:], owner_message_id])
        self.autorun.last_log = text
        self._publish_heather(text, source=autorun.SOURCE)
        self._show_auto_unread()

    def _show_auto_unread(self) -> None:
        if self.view != "chat" and not self._phone_conversation():
            unread = self.store.unread_count()
            self.ui.set_tray(unread=unread)
            self._push({"type": "unread", "count": unread})

    async def present(self, msg: dict, from_chat: bool, spoken: bool = False) -> None:
        """from_chat — ответ на его сообщение (тогда показываем, даже в «тишине»).
        spoken — голос уже звучит по ходу ответа (второй раз не озвучивать).
        Мини-лог авторежима (source="auto") — только в ленту и в счётчик непрочитанных: без
        пузыря, звона и голоса (шаги идут один за другим, каждый звучал бы поминутно)."""
        if msg.get("source") == autorun.SOURCE:
            self._show_auto_unread()
            return
        quiet = self._pc_quiet()
        speak = self.mode in ("voice", "walk", "both") and not spoken and not self.hush_turn and not quiet
        said = polish.spoken_answer(msg["text"], self.turn_behavior or {}) if speak else ""
        queue = self.mode in TALK
        remote = self._phone_voice()
        if self.view == "chat" or self._phone_conversation():
            if speak and not self.recording:
                self.voice.speak(said, queue=queue, remote=remote)
            return
        unread = self.store.unread_count()
        self.ui.set_tray(unread=unread)
        self._push({"type": "unread", "count": unread})
        if self.recording:
            # запись идёт: ни звука, ни голоса; пузырь — только не на записываемом экране
            mon = self.choose_monitor(avoid_recorded=True)
            if mon:
                self._bubble(mon, msg)
            else:
                self.pending_present.append(msg)
            return
        mon = self.choose_monitor() if self.mode not in TALK else None
        if mon:
            self._bubble(mon, msg)
        if speak:
            self.voice.speak(said, queue=queue, remote=remote)
        elif self.mode == "text" and not spoken and not self._on_phone_now():
            await self.voice.chime(self.prefs["chime_volume"])

    def choose_monitor(self, avoid_recorded: bool = False) -> str | None:
        """Неактивный монитор без полноэкранного окна; правый — первым."""
        cands = [o for o in self.outputs if not o["active"] and not o["fullscreen"]]
        if avoid_recorded:
            cands = [o for o in cands if not o["name"].startswith("eDP")]
        cands.sort(key=lambda o: -o["x"])
        return cands[0]["name"] if cands else None

    def _bubble(self, monitor: str, msg: dict) -> None:
        if self._phone_conversation():
            return
        self.bubble_count += 1
        self.ui.show_bubble(monitor, inline_img.preview(display_text(msg["text"])), msg["ts"],
                            self.bubble_count)
        if self.bubble_timer:
            self.bubble_timer.cancel()
        self.bubble_timer = self.loop.call_later(self.prefs["bubble_minutes"] * 60, self._collapse_bubble)

    def _collapse_bubble(self) -> None:
        self.bubble_timer = None
        self.bubble_count = 0
        self.ui.collapse_bubble()
