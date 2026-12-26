"""Активное устройство, голосовой режим и разрешённые команды сопряжённого телефона."""
from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path

from . import activity, library, avatar, config, inline_img, media, phone_link
from .phone import Client as PhoneClient

log = logging.getLogger(__name__)

MODE_RU = {"text": "только текст", "voice": "голосовой разговор", "both": "голос и текст",
           "walk": "прогулка", "silence": "тишина"}
TALK = ("voice", "walk")                  # режимы, где она слушает (микрофон или телефон)
# что телефону можно: остальное (кнопки «Разрешить», модули веера, открыть файл или ссылку
# на компьютере, снимок экрана) — только за компьютером
PHONE_CMDS = {"ready", "send", "set_mode", "hush", "send_now", "hold", "react", "load_older",
              "attach_data", "fetch", "view", "phone_net", "activity", "library"}


class Devices:
    async def set_mode(self, mode: str, src: str = "pc") -> None:
        """src — где нажали: "pc" (веер, хоткей) или id телефона. Голосовой разговор слушает
        там, где его включили последним; второй источник гаснет с одной строкой."""
        if mode not in MODE_RU:
            return
        if mode == "walk" and src == "pc":
            self._note("🚶 «Прогулка» включается с телефона — это голосовой разговор в наушниках.")
            self._push({"type": "mode", "mode": self.mode})
            return
        self._voice_request += 1
        talk = mode in TALK
        if talk and src == "pc":
            self._at_pc()
        if mode == self.mode and (not talk or (self.listener is not None and self.voice_src == src)):
            self._push({"type": "mode", "mode": mode})
            return
        prev = self.voice_src if self.mode in TALK else None
        self.mode = mode
        self.store.set("mode", mode)
        self._mode_file()
        if getattr(self, "mode_path", None) is not None:   # живое ядро (не тестовое)
            self.spawn(self.refresh_world())         # «Режим: …» в world.md — сразу, а не к замеру
        if mode in ("text", "silence"):
            self.voice.stop()
        self._push({"type": "mode", "mode": mode})
        self.ui.set_tray(mode=mode)
        self.add_event("mode", {"mode": mode})
        if talk:
            if prev is not None and prev != src:
                self._note("🎙 Голосовой разговор теперь " + ("с телефона" if src != "pc" else
                           "через микрофон компьютера") + ": слушаю там, где включили последним.")
            await self._listen_on(src)
        else:
            await self._listen_off()

    # ------------------------------------------------------------------ телефон
    def _push(self, obj: dict) -> None:
        """Ядро → все экраны: окно на компьютере и приложения на телефонах."""
        self.ui.push(obj)
        if self.phone is not None:
            self.phone.broadcast(obj)

    async def _show_pair(self) -> dict:
        """QR и код сопряжения — только в окне на компьютере: не в базу, не в журнал, не на
        телефоны. Код одноразовый, живёт 10 минут."""
        if self.phone is None:
            return {"ok": False, "result": "связь с телефоном выключена"}
        info = self.phone.new_pair_code()
        svg = ""
        try:
            p = await asyncio.create_subprocess_exec(
                "qrencode", "-t", "SVG", "-m", "2", "-s", "6", "-o", "-", info["qr"],
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            out, _ = await asyncio.wait_for(p.communicate(), 10)
            svg = out.decode("utf-8", "replace") if p.returncode == 0 else ""
        except (OSError, asyncio.TimeoutError):
            pass
        self.ui.command("open")
        self.ui.push({"type": "pair", "svg": svg, "code": info["code"], "host": info["host"],
                      "port": info["port"], "fp": info["fp"][:16], "ttl_min": info["ttl_min"]})
        log.info("сопряжение: код выдан (показан в окне чата)")
        return {"ok": True, "result": "QR сопряжения — в окне чата (действует 10 минут)"}

    def _phone_state(self) -> dict:
        st = self.phone.status() if self.phone is not None else {}
        return {"type": "phone_state", "paired": st.get("paired", 0),
                "net": "everywhere" if st.get("internet") else "home",
                "online": st.get("online", 0), "tunnel": bool(st.get("tunnel")),
                "paths": st.get("paths", []), "talk_src": "phone" if self.voice_src not in (
                    None, "pc") else self.voice_src or ""}

    def _phone_status(self) -> None:
        self._push(self._phone_state())

    def _phone_hello(self, c: PhoneClient) -> None:
        if self.voice_src == c.dev_id:
            if c.fresh:
                # приложение перезапустили: микрофон сам не включается никогда
                self._voice_off_now("приложение на телефоне перезапущено")
            else:
                # связь вернулась посреди разговора — продолжаем, как дозвон в звонке
                c.send({"type": "talk", "on": True, "walk": self.mode == "walk"})
                if self.listener is not None and self.listen_state == "nolink":
                    self._listen_ui("muted" if self.listener.muted else "listening")
                log.info("разговор с телефона: связь вернулась")
        self._phone_status()

    def _phone_gone(self, c: PhoneClient) -> None:
        if (self.voice_src == c.dev_id and self.phone is not None
                and self.phone.device_client(c.dev_id) is None):
            log.info("разговор с телефона: связь пропала — жду, разговор не выключаю")
            self._listen_ui("nolink")
        self._phone_status()

    def _phone_audio(self, c: PhoneClient, pcm: bytes) -> None:
        lis = self.listener
        if (self.voice_src != c.dev_id or lis is None or not lis.running or lis.muted
                or self.phone is None or self.phone.device_client(c.dev_id) is not c):
            return                       # не тот источник или она говорит — звук выброшен
        lis.feed(pcm)

    @staticmethod
    def _in_media(path) -> Path | None:
        """Путь внутри media/ (после раскрытия ссылок) и это файл — иначе None."""
        try:
            p = Path(str(path)).resolve()
            p.relative_to(config.MEDIA.resolve())
        except (ValueError, OSError, RuntimeError):
            return None
        return p if p.is_file() else None

    def _avatar_uri(self) -> str:
        if getattr(self, "_avatar_cache", None):
            return self._avatar_cache
        import base64
        import io
        src = config.SELF / "portrait.jpg"
        try:
            from PIL import Image
            im = Image.open(src).convert("RGB")
            im.thumbnail((256, 256))
            buf = io.BytesIO()
            im.save(buf, "JPEG", quality=85)
            data = buf.getvalue()
        except Exception:  # noqa: BLE001 — без Pillow: как есть
            try:
                data = src.read_bytes()
            except OSError:
                data = b""
        self._avatar_cache = "data:image/jpeg;base64," + base64.b64encode(data).decode()
        return self._avatar_cache

    def _phone_init(self) -> dict:
        msgs = [self._ui_msg(m) for m in self.store.messages(limit=40)]
        return {"type": "init", "avatar": self._avatar_uri(), "session_tokens": self.session_ctx,
                "avatars": avatar.uris(config.SELF / "portrait.jpg", 4),
                "colors": getattr(self.ui, "colors", {}) or {}, "history": msgs,
                "mode": self.mode, "unread": self.store.unread_count(), "fan_extra": [],
                "listen": self.listen_state, "status": "думает…" if self.busy else "рядом",
                "auto": self.autorun.public(), "actions": list(self.autorun.actions)}

    async def _phone_cmd(self, c: PhoneClient, cmd: dict) -> None:
        """Команды с телефона: только из PHONE_CMDS. Всё остальное — за компьютером."""
        name = cmd.get("cmd")
        if name not in PHONE_CMDS:
            log.warning("телефон: команда %r не разрешена — пропускаю", str(name)[:40])
            return
        if name == "activity":
            await activity.handle(self, cmd, client=c)
        elif name == "ready":
            c.send(self._phone_init())
            for card in self.cards.values():
                if not card.get("decided"):
                    c.send({"type": "card", "card": card["card"]})
            c.send(self._phone_state())
        elif name == "library":
            await library.handle(self, cmd, c)
        elif name == "send":
            atts = []
            for a in cmd.get("attachments") or []:
                p = self._in_media(a.get("path")) if isinstance(a, dict) else None
                if p is not None:            # только то, что уже лежит у неё в media/
                    atts.append(media._att(p, str(a.get("name") or p.name)[:200],
                                           str(a.get("mime") or "")))
            draft = cmd.get("draft")
            text = str(cmd.get("text") or "")[:20000].strip()
            stored = None
            if draft is not None:
                if (not isinstance(draft, str) or not 1 <= len(draft) <= 80 or len(atts) != len(cmd.get("attachments") or []) or len(str(cmd.get("text") or "")) > 20000
                        or not atts and not str(cmd.get("text") or "").strip()):
                    c.send({"type": "draft_result", "draft": draft, "ok": False})
                    return
                stored = self.store.add_message("user", text, atts, receipt=(c.dev_id, draft), quote=cmd.get("quote"))
                c.send({"type": "draft_result", "draft": draft, "ok": stored.get("receipt_only", True)})
                if "receipt_only" in stored:
                    return
            self.phone_dev = c.dev_id
            await self.user_message(text, atts, phone=True, stored=stored)
        elif name == "set_mode":
            await self.set_mode(str(cmd.get("mode", "")), src=c.dev_id)
        elif name in ("hush", "send_now", "hold"):
            if name != "hush" and self.voice_src != c.dev_id:
                return                       # «отправить»/«подожди» — только своему разговору
            self.voice_key({"send_now": "send-now"}.get(name, name))
        elif name == "react":
            try:
                self.store.set_reaction(int(cmd.get("id", 0)), max(-1, min(1, int(cmd.get("value", 0)))))
                self._samples_soon()
            except (TypeError, ValueError):
                pass
        elif name == "load_older":
            try:
                before = int(cmd.get("before", 0))
            except (TypeError, ValueError):
                before = 0
            older = self.store.messages(before_id=before, limit=40) if before > 0 else []
            c.send({"type": "older", "messages": [self._ui_msg(m) for m in older]})
        elif name == "attach_data":
            b64 = str(cmd.get("b64") or "")
            token = str(cmd.get("token") or "")[:80]
            if len(b64) > phone_link.UPLOAD_MAX_BYTES * 4 // 3 + 16:
                c.send({"type": "attachment", "token": token, "att": None,
                        "error": "файл больше 25 МБ — такие с телефона не принимаю"})
                return
            await self._attach(token, lambda: [media.from_base64(
                str(cmd.get("name") or "")[:200], str(cmd.get("mime") or "")[:100], b64)],
                reply=c.send)
        elif name == "fetch":
            try:
                rid = int(cmd.get("rid"))
            except (TypeError, ValueError):
                return
            p = self._in_media(cmd.get("path"))
            if p is None:                    # картинка из метки [img:…] (media/ или tmp/gen/)
                r = inline_img.resolve(str(cmd.get("path") or ""))
                p = r[0] if r and os.path.isabs(str(cmd.get("path") or "")) else None
            if p is None:
                c.send({"type": "file_error", "rid": rid, "text": "файла нет (или он не из чата)"})
                return
            await self.phone.send_file(c, rid, p, {"name": p.name, "mime": media.mime_of(p),
                                                    "size": p.stat().st_size})
        elif name == "view":
            if cmd.get("view") == "chat":
                self.mark_read()
        elif name == "phone_net":
            self.phone.set_internet(cmd.get("value") == "everywhere")
            self._phone_status()

    async def _select_phone(self, *, voice=False):
        self._at_phone()
        if not voice and self.mode in TALK and self.voice_src != self.phone_dev:
            # Гасим и работающий микрофон, и незавершённый запуск на ПК.
            if self.listener is not None:
                self.listener.kill_now()
            await self.set_mode("both", src=self.phone_dev)

    def _at_phone(self) -> None:
        """Hide an existing preview and discard any postponed desktop notification."""
        self.on_phone = True
        if getattr(self, "phone_dev", None):
            self.store.set("chat_phone", self.phone_dev)
        if getattr(self, "pending_present", None):
            self.pending_present.clear()
        if getattr(self, "bubble_timer", None):
            self.bubble_timer.cancel()
        if getattr(self, "bubble_count", 0) or self.view == "bubble":
            self._collapse_bubble()
        self.ui.set_tray(unread=0)
        self.ui.push({"type": "unread", "count": 0})

    def _phone_conversation(self) -> bool:
        # During a voice call the source is known before the first transcript arrives.
        return bool(getattr(self, "on_phone", False) or getattr(self, "voice_src", None) not in (None, "pc"))

    def _on_phone_now(self) -> bool:
        """Хозяин на телефоне, а режим не разговор (в разговоре голос и так идёт туда, где
        слушают). Тогда колонки и звонок компьютера молчат."""
        return bool(getattr(self, "on_phone", False)) and self.mode not in TALK

    def _phone_voice(self):
        """Фабрика проигрывателя на телефоне, если хозяин на нём и телефон на связи; иначе None."""
        dev = getattr(self, "phone_dev", None)
        ph = self.phone
        if not self._on_phone_now() or not dev or ph is None or ph.device_client(dev) is None:
            return None
        return lambda: ph.player(dev)

    def _pc_quiet(self) -> bool:
        """Голос не звучит совсем: хозяин на телефоне, а телефон не на связи (в колонки — нет)."""
        return self._on_phone_now() and self._phone_voice() is None

    def _at_pc(self) -> None:
        if getattr(self, "on_phone", False):
            log.info("хозяин снова у компьютера: голос на компьютере как обычно")
            self.store.set("chat_phone", None)
        self.on_phone = False
