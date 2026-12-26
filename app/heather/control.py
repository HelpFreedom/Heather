"""Локальный сокет управления и команды модулей Хизер."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid

from . import activity, config, conversation, image_delivery, outcomes, reminders, study
from .attention import HOME_KINDS, duty_instruction
from .devices import MODE_RU

log = logging.getLogger("heather.brain.control")


class Control:
    async def _ctl_conn(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            line = await reader.readline()
            if not line:
                return
            try:
                req = json.loads(line)
            except ValueError:
                req = {}
            try:
                resp = await self._ctl(req)
            except Exception as e:  # noqa: BLE001
                log.exception("ошибка в команде %s", req.get("op"))
                resp = {"ok": False, "result": f"ошибка: {e}"}
            writer.write((json.dumps(resp, ensure_ascii=False) + "\n").encode())
            await writer.drain()
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()

    async def _ctl(self, req: dict) -> dict:
        if not isinstance(req, dict) or not isinstance(req.get("op"), str):
            return {"ok": False, "result": "Нужна команда с полем op."}
        op = req.get("op")
        if op == "memory":
            return await self._memory_control(req)
        if op == "consider":
            if self.proactive_tool_blocked(str(req.get("tool", ""))):
                return {"ok": False, "hold": "Во время инициативы или дописки не запускай новые дела и таймеры."}
            decision = getattr(self, "decision", None)
            if decision and self.turn_lock.locked() and not self.turn_abort and self.drawing_plan is decision.plan:
                limit = (self.behavior.options().get("image_batch_limit")
                         if "frames" in req and self.behavior else None)
                if reason := decision.before(req.get("tool"), req.get("minutes"), request=req, batch_limit=limit):
                    self.add_event("behavior_rule", {"stage": "before_action", "rules": sorted(decision.holds)})
                    return {"ok": False, "hold": "Локальная проверка до отправки. " + reason}
                if hint := decision.hints(req.get("tool"), self.behavior, self.store):
                    return {"ok": True, "hint": hint}
            return {"ok": True}
        if op == "drawing":
            return self._drawing_command(req)
        if op == "browser":
            return await self._firefox_control(req.get("args") or {}, owner=True)
        if op in ("toggle", "open", "fan", "close"):
            self.ui.command(op)
            return {"ok": True, "result": "ок"}
        if op == "tool":
            return await self.tool(req.get("role", "chat"), req.get("name", ""), req.get("args") or {})
        if op == "event":
            return self._module_event(req)
        if op == "pair":                   # показать QR сопряжения телефона в окне чата
            return await self._show_pair()
        if op == "phones":
            if self.phone is None:
                return {"ok": False, "result": "связь с телефоном выключена"}
            st = self.phone.status()
            lines = [f"связь: {'везде (через интернет)' if st['internet'] else 'только дома'}"
                     f"{', туннель готов' if st['tunnel'] else ''}"]
            online = {c.dev_id for c in self.phone.clients}
            for d in self.phone.devices.devices:
                lines.append(f"{d['id']}  {d['name']}  с {d.get('added', '?')}"
                             f"{'  · на связи' if d['id'] in online else ''}"
                             f"{'' if d.get('node_id') else '  · узел iroh ещё не известен'}")
            if len(lines) == 1:
                lines.append("сопряжённых телефонов нет (heather-ctl pair)")
            return {"ok": True, "result": "\n".join(lines)}
        if op == "revoke":
            if self.phone is None:
                return {"ok": False, "result": "связь с телефоном выключена"}
            dev = self.phone.revoke(str(req.get("id", "")))
            if dev is None:
                return {"ok": False, "result": "нет такого устройства (heather-ctl phones)"}
            if self.voice_src == dev["id"]:
                self._voice_off_now("телефон отозван")
            if self.phone_dev == dev["id"]:
                self._at_pc()
                self.phone_dev = None
            self._phone_status()
            return {"ok": True, "result": f"отозван: {dev['name']}"}
        if op == "poke":                   # ручной повод (проверка пузырей и т. п.)
            reason = str(req.get("reason") or "проверка: напиши хозяину пару тёплых слов")
            self.spawn(self.initiative(reason, force=True))
            return {"ok": True, "result": "ок"}
        if op in ("activity", "usage"):
            await self._refresh_quota()
        if op == "activity":
            return {"ok": True, "result": activity.snapshot(self)}
        if op == "health":
            return {"ok": True, "result": outcomes.health(self)}
        if op == "status":
            return {"ok": True, "result": self.moment_text()}
        if op == "usage":
            return {"ok": True, "result": self.usage_text()}
        if op == "rules" and self.behavior is not None:
            try:
                report = self.behavior.status()
                counts = conversation.corrections(self.store)
                if counts:
                    report += "\nСрабатывания проверок за последние сутки"
                    for key, count in counts.most_common():
                        report += f"\n{key} · {count}"
                return {"ok": True, "result": report}
            except (OSError, ValueError):
                return {"ok": False, "result": "Не удалось прочитать реестр правил."}
        if op == "followups":              # журнал дописок: что отправлено, что нет и почему
            return {"ok": True, "result": self.followup.journal_text()}
        if op == "auto":                   # авторежим: состояние и последние решения
            return {"ok": True, "result": self.autorun.status_text()}
        if op == "auto_on":
            return self.autorun.enable(study_only=req.get("study_only") is True)
        if op == "auto_off":
            self.autorun.disable("команда")
            return {"ok": True, "result": "Авторежим выключен."}
        if self.study is not None and (op == "study" or op.startswith("study_")):
            return await self._study_command(op, req)
        if op == "gate":                   # модулям: можно ли сейчас действовать мышью и клавиатурой
            gate = {"locked": bool(self.screen_locked), "recording": bool(self.recording),
                    "away": bool(self.away), "auto": bool(self.autorun.on)}
            return {"ok": True, "result": gate}
        if op == "settings":               # открыть окно настроек (можно повесить на клавишу)
            self.ui.push({"type": "settings_open"})
            self.ui.command("open")
            return {"ok": True, "result": "ок"}
        if op == "forget":                 # стереть переписку за период (вместо удаления базы)
            try:
                since, until = float(req.get("since")), float(req.get("until") or time.time())
            except (TypeError, ValueError):
                return {"ok": False, "result": "нужны since и until (время в секундах)"}
            return await self.forget(since, until, dry=bool(req.get("dry")),
                                     logs=req.get("logs") is not False)
        if op == "new-session":            # начать разговор с новой сессии (переписка цела)
            if not self.store.get("session_id"):
                return {"ok": True, "result": "сессии и так нет — следующая реплика начнёт новую"}
            self._mark_rotate("по команде хозяина")
            if not self.turn_lock.locked():
                self.spawn(self._rotate_if_needed())
            return {"ok": True, "result": "новая сессия начнётся со следующей реплики "
                                          "(переписка, память и записка-передача на месте)"}
        if op in ("send-now", "hold", "hush"):          # хоткеи голосового разговора
            return self.voice_key(op)
        if op == "mode":                                 # хоткей: сменить режим
            mode = str(req.get("mode", ""))
            if mode not in MODE_RU:
                return {"ok": False, "result": f"режимы: {', '.join(MODE_RU)}"}
            self.spawn(self.set_mode(mode))
            return {"ok": True, "result": "ок"}
        if op == "say" and config.DEV:      # только в тестовом режиме: сообщение «от хозяина»
            self.spawn(self.user_message(str(req.get("text", "")), []))
            return {"ok": True, "result": "ок"}
        return {"ok": False, "result": f"неизвестная команда {op}"}

    def _drawing_command(self, req):
        plan = self.drawing_plan
        if not plan or not self.turn_lock.locked() or self.turn_abort:
            return {"ok": False, "result": "Активное поручение уже завершено."}
        if "delivery_status" in req:
            job = req["delivery_status"]
            managed = isinstance(job, str) and self.store.watching_image(job)
            return {"ok": True, "managed": managed}
        if "accepted" in req:
            token, job = req.get("token"), req["accepted"]
            if not isinstance(token, str) or token not in plan.pending or not isinstance(job, str):
                return {"ok": False}
            jobs = plan.accepted.setdefault(token, set())
            if len(jobs) >= len(plan.pending[token]):
                return {"ok": False}
            image_delivery.register(self, [job], plan.pending[token])
            jobs.add(job)
            return {"ok": True}
        if "release" in req:
            token = req["release"]
            if not isinstance(token, str):
                return {"ok": False}
            signatures = plan.pending.get(token)
            pending = plan.waiting.copy()
            payments = req.get("payments")
            if token in plan.pending and isinstance(payments, list) and hasattr(self.store, "work"):
                ev = getattr(self, "turn_evidence", None)
                key = ev.frames.get(tuple(signatures)) if ev else None
                for i, payment in enumerate(payments[:len(plan.pending[token])]):
                    if isinstance(payment, dict):
                        self.store.work.payment(payment.get("id") or f"{token}-{i}",
                                                payment.get("cost"), image_delivery.owner_message(self),
                                                (ev.turn, key) if key else None)
            plan.release(token, req.get("unused", ()), req.get("waiting", ()))
            image_delivery.register(self, plan.waiting - pending, signatures)
            for job in plan.accepted.pop(token, set()) - plan.waiting:
                self.store.close_image(job)
            return {"ok": True}
        if "resolved" in req:
            if not isinstance(req["resolved"], str):
                return {"ok": False}
            plan.waiting.discard(req["resolved"])
            if hasattr(self.store, "close_image"):
                self.store.close_image(req["resolved"])
            return {"ok": True}
        try:
            limit = self.behavior.options().get("image_batch_limit") if self.behavior else None
            token = plan.reserve(req, limit)
            if ev := getattr(self, "turn_evidence", None):
                ev.image_reserved = True
            self.turn_used_tool = True
            return {"ok": True, "token": token}
        except ValueError as err:
            self.add_event("behavior_rule", {"stage": "before_submit", "rules": ["drawing"]})
            if ev := getattr(self, "turn_evidence", None):
                ev.local_hold = True
            return {"ok": False, "result": "Локальная проверка до отправки. " + str(err)}

    def _module_event(self, req):
        name = str(req.get("module", "?"))[:40]
        text = str(req.get("text", ""))[:600]
        kind = str(req.get("kind", "event"))[:40]
        if (name == study.MODULE and kind in ("research_done", "research_failed")
                and self.study is not None and self.study.owns_event(req.get("request_id"), req.get("job_id"))):
            return {"ok": True, "result": "принято самообучением"}
        timers = None
        if (name, kind) == ("heather-timers", "timer") and hasattr(self.store, "accept_timers"):
            batch = req.get("timers")
            if batch is None:  # предыдущая версия датчика
                batch = [{"key": uuid.uuid4().hex, "text": text}]
            if (not isinstance(batch, list) or not 1 <= len(batch) <= 20 or
                    any(not isinstance(t, dict) or not isinstance(t.get("key"), str)
                        or not 1 <= len(t["key"]) <= 100 or not isinstance(t.get("text"), str)
                        or not 1 <= len(t["text"]) <= 600 for t in batch)):
                return {"ok": False, "result": "Проверь список таймеров."}
            timers = self.store.accept_timers([(t["key"], t["text"]) for t in batch])
            if not timers:
                return {"ok": True, "result": "уже принято"}
        urgency = req.get("urgency", "normal")
        last = self.urgent_seen.get(name, 0.0)
        if urgency == "high":
            if time.time() - last < 60:
                urgency = "normal"          # срочное — не чаще раза в минуту от модуля
            else:
                self.urgent_seen[name] = time.time()
        self.add_event(f"module:{name}:{kind}", {"text": text, "urgency": urgency})
        if name == "deep-research" and kind == "research_done":
            reminders.trigger(self, "research")
        if name == "gearcube-guard" and kind in HOME_KINDS and self.home is not None \
                and self.home.enabled:
            # уход и возвращение ведёт программа (homewatch.py): ни её, ни нервную систему
            # по ним не будят
            if kind == "returned":
                self.home.returned(cube_hint=True)
            else:
                self.home.gone("модуль куба: " + kind)
            return {"ok": True, "result": "принято"}
        instr = duty_instruction(name, kind, text)
        if instr:
            # дежурство: будить без оценки «писать ли хозяину» (её ведёт нервная система)
            log.info("нервная система [module:%s:%s]: дежурство — бужу без оценки", name, kind)
            self.add_event("triage", {"kind": f"module:{name}", "wake": True,
                                      "reason": f"дежурство ({kind})"})
            self.spawn(self.duty(name, instr, timers=timers))
        else:
            self.spawn(self.triage(f"module:{name}", f"Модуль «{name}»: {text}",
                                   urgent=urgency == "high"))
        return {"ok": True, "result": "принято"}

    async def _study_command(self, op, req):
        if op == "study":
            return {"ok": True, "result": self.study.status()}
        if op == "study_recover":
            state = self.study.state()
            pending = state.get("pending") or {}
            ids = req.get("messages")
            if (self.autorun.on or self.study.enabled() or self.turn_lock.locked()
                    or getattr(self, "_pending_owner_turns", 0)
                    or not pending.get("id") or req.get("request") != pending["id"]):
                return {"ok": False, "result": "Для восстановления нужна та же остановленная ветка."}
            if (not isinstance(ids, list) or not 1 <= len(ids) <= 12
                    or any(type(mid) is not int or not 0 < mid < 2**63 for mid in ids)):
                return {"ok": False, "result": "Нужны номера реплик хозяина из чата."}
            for mid in ids:
                if mid <= state.get("owner_last_id", 0) and mid not in state.get("owner_inbox", []):
                    return {"ok": False, "result": "Эти реплики предшествуют уже учтённому уточнению."}
                msg = self.store.message(mid)
                if (not msg or msg["role"] != "user" or msg["source"] not in ("chat", "voice")
                        or not msg["text"] or msg["attachments"]):
                    return {"ok": False, "result": "Не найдена исходная текстовая реплика хозяина."}
            self.study.queue_owner_messages(ids)
            return {"ok": True, "result": "Реплики привязаны к ветке. Самообучение на паузе."}
        if op == "study_stats":
            stats = self.store.study_activity()
            return {"ok": True, "result": (
                f"Карточек {stats['cards']} · с допуском в рабочую память {stats['applicable']}.\n"
                f"Выдач рабочих уроков {stats['retrievals']} · заявленных применений {stats['applied']}.\n"
                f"Исходы по наблюдению Хизер — успехов {stats['reported_success']}, "
                f"ошибок {stats['reported_errors']}.\n"
                f"Подтверждено хозяином — успехов {stats['confirmed_success']}, "
                f"ошибок {stats['confirmed_errors']}.\n"
                + self.study.practical_stats())}
        if op == "study_result":
            key = req.get("id")
            if not isinstance(key, str) or not re.fullmatch(r"[a-f0-9]{8,64}", key):
                return {"ok": False, "result": "Нужен идентификатор проверки из карточки или чата."}
            card = self.store.study_card(key)
            if card and card.get("script_run"):
                return {"ok": True, "result": {k: card[k] for k in
                        ("id", "question", "criterion", "script_run", "script_first_error") if k in card}}
            entry = self.store.trial_detail(key)
            if entry is None:
                return {"ok": False, "result": "Однозначная проверка с таким идентификатором не найдена."}
            return {"ok": True, "result": entry}
        if op == "study_find":
            query = str(req.get("query") or "")[:400]
            if self.memory is not None:
                matches = await self.memory.search(query, {"lesson"}, 8)
                if matches:
                    cards = [self.store.study_card(e.id.removeprefix("lesson:")) for e in matches]
                    return {"ok": True, "result": "\n\n".join(
                        self.study.card_text(c, self.store.study_usage(c["id"]))
                        for c in cards if c)}
            return {"ok": True, "result": self.study.find(query)}
        if op == "study_on":
            return self.study.enable(req.get("direction", ""))
        if op == "study_off":
            return self.study.disable()
        return {"ok": False, "result": f"неизвестная команда {op}"}
