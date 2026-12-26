"""Команды окна, представление сообщений, настройки и вложения."""
from __future__ import annotations

import asyncio
import logging
import os
import time

from . import activity, config, inline_img, library, media, modules, samples, settings
from .memory_engine import service as memory_service
from .voice import display_text

log = logging.getLogger("heather.brain.desktop")
DELIVERED_KEY = "delivered_upto"        # сообщения хозяина до этого id она получила


class Desktop:
    def ui_ready(self) -> None:
        """Окно загрузилось — отдать историю и состояние."""
        self.loop.call_soon_threadsafe(self._send_init)

    def _send_init(self) -> None:
        msgs = [self._ui_msg(m) for m in self.store.messages(limit=40)]
        self.ui.init(history=msgs, mode=self.mode, unread=0 if self._phone_conversation() else self.store.unread_count(),
                     fan_extra=modules.fan_items(), listen=self.listen_state,
                     auto=self.autorun.public(), actions=list(self.autorun.actions))
        for c in self.cards.values():
            if not c.get("decided"):
                self.ui.push({"type": "card", "card": c["card"]})
        if self.phone is not None:
            self.ui.push(self._phone_state())
        self.ui.push({"type": "voice_volume", "value": self.voice.volume})
        self._push_usage()

    def set_voice_volume(self, value) -> None:
        """Ползунок «мой голос» в панели плеера: 0–100 %, сохраняется в prefs.json и действует со
        следующей реплики вслух. Неверное значение — молча не трогаем, окну — текущее."""
        v = None
        if not isinstance(value, bool):             # True — не 1 %
            try:
                v = int(round(float(value)))
            except (TypeError, ValueError, OverflowError):
                v = None
        if v is not None and 0 <= v <= 100 and v != self.voice.volume:
            self.prefs = config.save_pref("voice_volume", v)
            self.voice.volume = v
            log.info("громкость голоса: %d %%", v)
        self.ui.push({"type": "voice_volume", "value": self.voice.volume})

    def _ui_msg(self, m: dict) -> dict:
        d = dict(m)
        d.update(library.meta(self.store, d.get("id")))
        d["attachments"] = [a for a in d.get("attachments", [])]
        if d["role"] == "heather":
            d["text"] = display_text(inline_img.linked_text(d["text"], d["attachments"]))
            d["attachments"] = [a for a in d["attachments"] if not (isinstance(a, dict) and a.get("inline_only"))]
            parts = inline_img.parts(d["text"])          # [img:путь|подпись] — картинка на месте
            if parts:
                d["parts"] = parts
                shown = {p["img"]["path"] for p in parts if p.get("img")}
                # файл из send_file, уже стоящий в тексте меткой, второй раз под текстом не нужен
                d["attachments"] = [a for a in d["attachments"] if not (
                    isinstance(a, dict) and isinstance(a.get("path"), str)
                    and os.path.realpath(a["path"]) in shown)]
        elif d["role"] == "user":
            d["delivered"] = d["id"] <= int(self.store.get(DELIVERED_KEY) or 0)
        return d

    async def on_ui(self, cmd: dict) -> None:
        c = cmd.get("cmd")
        if c == "activity":
            await activity.handle(self, cmd)
        elif c == "library":
            await library.handle(self, cmd)
        elif c == "send":
            await self.user_message(str(cmd.get("text") or ""), cmd.get("attachments") or [], quote=cmd.get("quote"))
        elif c == "set_mode":
            await self.set_mode(cmd.get("mode", "text"))
        elif c == "hush":
            self.voice_key("hush")
        elif c == "voice_volume":
            self.set_voice_volume(cmd.get("value"))
        elif c == "react":
            self.store.set_reaction(int(cmd.get("id", 0)), int(cmd.get("value", 0)))
            self._samples_soon()
        elif c == "load_older":
            try:
                before = int(cmd.get("before", 0))
            except (TypeError, ValueError):
                before = 0
            older = self.store.messages(before_id=before, limit=40) if before > 0 else []
            self.ui.push({"type": "older", "messages": [self._ui_msg(m) for m in older]})
        elif c == "card":
            self.decide_card(str(cmd.get("id")), bool(cmd.get("allow")))
        elif c == "attach_data":
            await self._attach(cmd.get("token"), lambda: [media.from_base64(
                str(cmd.get("name") or ""), str(cmd.get("mime") or ""), str(cmd.get("b64") or ""))])
        elif c == "attach_uris":
            await self._attach(cmd.get("token"), lambda: media.from_uris(list(cmd.get("uris") or [])))
        elif c == "attach_paths":
            await self._attach(cmd.get("token"), lambda: [media.from_path(p) for p in cmd.get("paths") or []])
        elif c == "attach_screenshot":
            await self._screenshot(cmd.get("token"))
        elif c == "auto_toggle":            # кнопка авторежима (была: снимок области экрана)
            self.autorun.toggle()
        elif c == "settings_get":
            await self._refresh_quota()
            self.ui.push(settings.snapshot(self))
        elif c == "memory_graph" and self.memory is not None:
            query = str(cmd.get("query") or "")[:300]
            focus = str(cmd.get("focus") or "")[:240]
            data = await self.memory.graph(query, history=cmd.get("history") is True)
            engine = self.adaptive_memory()
            if engine is not None:
                data = await engine.graph_overlay(data, focus)
            self.ui.push({"type": "memory_graph", "request": cmd.get("request"), **data})
        elif c == "memory_detail" and self.memory is not None:
            key = str(cmd.get("id") or "")[:240]
            data = self.memory.detail(key)
            self.ui.push({"type": "memory_detail", "id": key, "detail": data})
        elif c == "memory_feedback" and self.memory is not None:
            key = str(cmd.get("id") or "")[:240]
            mid, outcome = cmd.get("message_id"), cmd.get("outcome")
            if (key.startswith("lesson:") and type(mid) is int
                    and outcome in ("success", "error", "unattributed", None)):
                self.store.study_feedback(key.removeprefix("lesson:"), mid, outcome)
                self.ui.push({"type": "memory_detail", "id": key, "detail": self.memory.detail(key), "refresh_links": True})
        elif c == "memory_link_review" and self.memory is not None:
            args = (str(cmd.get("from") or "")[:240], str(cmd.get("to") or "")[:240],
                    str(cmd.get("kind") or "")[:20], str(cmd.get("version") or "")[:128], cmd.get("verdict"))
            engine = self.adaptive_memory()
            ok = await engine.review(*args) if engine and cmd.get("typed") is True else self.memory.review_link(*args)
            self.ui.push({"type": "memory_link_reviewed", "ok": ok})
        elif c == "settings_set":
            ok, note = settings.apply(self, str(cmd.get("id") or ""), cmd.get("value"))
            if ok and cmd.get("id") in {"pref:" + key for key in memory_service.SWITCHES}:
                engine = self.adaptive_memory()
                if self.memory_next is not None:
                    await self.memory_next.cancel_background()
                    self.memory_next.invalidate()
                if engine:
                    engine.tick()
            self.ui.push({"type": "settings_saved", "id": cmd.get("id"), "ok": ok, "note": note})
            self.ui.push(settings.snapshot(self))
        elif c == "settings_action":
            note = await self._settings_action(str(cmd.get("action") or ""), cmd.get("value"))
            self.ui.push({"type": "settings_saved", "id": "action:" + str(cmd.get("action")),
                          "ok": True, "note": note})
            self.ui.push(settings.snapshot(self))
        elif c == "phone_pair":
            await self._show_pair()
        elif c == "phone_net" and self.phone is not None:
            self.phone.set_internet(cmd.get("value") == "everywhere")
            self._phone_status()
        elif c == "fan_action":
            ok = self.sensors.send(str(cmd.get("module")), {"op": "fan_action", "id": cmd.get("action")})
            if not ok:
                self.ui.push({"type": "note", "text": "Модуль сейчас не запущен."})
        elif c == "view":
            self.view = cmd.get("view", "hidden")
            if self.view == "chat":
                if self.quota_monitor:
                    self.spawn(self._refresh_quota())
                self._at_pc()
                self.mark_read()
                if self.bubble_timer:
                    self.bubble_timer.cancel()
                    self.bubble_timer = None
                self.bubble_count = 0

    async def _settings_action(self, action: str, value) -> str:
        """Кнопки окна настроек: новая сессия, забыть последние часы, телефон."""
        if action == "new_session":
            return (await self._ctl({"op": "new-session"}))["result"]
        if action == "forget_hours":
            try:
                hours = max(0.25, min(72.0, float(value)))
            except (TypeError, ValueError):
                return "сколько часов забыть — числом"
            now = time.time()
            return (await self.forget(now - hours * 3600, now))["result"]
        if self.phone is None:
            return "связь с телефоном выключена"
        if action == "phone_net":
            self.phone.set_internet(value == "everywhere")
            self._phone_status()
            return "связь: везде" if value == "everywhere" else "связь: только дома"
        if action == "phone_revoke":
            return (await self._ctl({"op": "revoke", "id": str(value or "")}))["result"]
        if action == "phone_pair":
            return (await self._show_pair())["result"]
        return "такой кнопки нет"

    async def _attach(self, token, fn, reply=None) -> None:
        reply = reply or self.ui.push        # ответ — тому экрану, откуда прислали
        try:
            atts = await asyncio.to_thread(fn)
        except media.MediaError as e:
            reply({"type": "attachment", "token": token, "att": None, "error": str(e)})
            return
        except OSError as e:
            reply({"type": "attachment", "token": token, "att": None,
                          "error": f"не получилось взять файл: {e}"})
            return
        if not atts:
            reply({"type": "attachment", "token": token, "att": None})
        for i, a in enumerate(atts):
            reply({"type": "attachment", "token": token if i == 0 else f"{token}_{i}", "att": a})

    async def _screenshot(self, token) -> None:
        reply = self.ui.push
        self.ui.hide_for_capture()
        await asyncio.sleep(0.35)
        try:
            sl = await asyncio.create_subprocess_exec("slurp", stdout=asyncio.subprocess.PIPE,
                                                      stderr=asyncio.subprocess.DEVNULL)
            geom, _ = await sl.communicate()
            geom = geom.decode().strip()
            if sl.returncode != 0 or not geom:
                reply({"type": "attachment", "token": token, "att": None})
                return
            path = media._target("снимок.png")
            g = await asyncio.create_subprocess_exec("grim", "-g", geom, str(path),
                                                     stderr=asyncio.subprocess.PIPE)
            _, err = await g.communicate()
            if g.returncode != 0:
                reply({"type": "attachment", "token": token, "att": None,
                              "error": f"grim: {err.decode()[:200]}"})
                return
            reply({"type": "attachment", "token": token, "att": media._att(path, "снимок.png")})
        finally:
            self.ui.restore_after_capture()

    def _delivered(self, mid: int) -> None:
        if mid > int(self.store.get(DELIVERED_KEY) or 0):
            self.store.set(DELIVERED_KEY, mid)
        self._push({"type": "delivered", "upto": int(self.store.get(DELIVERED_KEY) or mid)})

    def mark_read(self) -> None:
        if self.store.unread_count():
            self.store.mark_read()
        self.ui.set_tray(unread=0)
        self._push({"type": "unread", "count": 0})

    def _samples_soon(self) -> None:
        """Реакция хозяина изменилась — обновить memory/samples.md (образцы её реплик)."""
        if getattr(self.store, "reacted", None) is None or self.loop is None:
            return

        async def run():
            try:
                await asyncio.to_thread(samples.rebuild, self.store)
            except Exception:  # noqa: BLE001
                log.exception("samples.md не обновился")
        self.spawn(run())

    def _note(self, text: str) -> None:
        msg = self.store.add_message("note", text)
        self._push({"type": "message", "message": self._ui_msg(msg)})
