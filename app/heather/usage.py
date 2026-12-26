"""Учёт расхода моделей и обновление информации о квоте."""
from __future__ import annotations

import asyncio
from datetime import datetime
import logging

from . import autorun, claude, quota

log = logging.getLogger("heather.brain.usage")


class Usage:
    def _count_usage(self, ev: dict) -> None:
        """Расход одного запроса к модели внутри реплики (событие от ChatProcess)."""
        u = ev.get("usage") or {}
        if self._turn_use is None:
            self._turn_use = {}
        acc = self._turn_use.setdefault(ev.get("model") or "?", {
            "requests": 0, "inp": 0, "cw": 0, "cr": 0, "out": 0, "ctx": 0})
        acc["requests"] += 1
        acc["inp"] += int(u.get("input_tokens") or 0)
        acc["cw"] += int(u.get("cache_creation_input_tokens") or 0)
        acc["cr"] += int(u.get("cache_read_input_tokens") or 0)
        acc["out"] += int(u.get("output_tokens") or 0)
        if ev.get("main"):                   # подзадачи (Agent) в размер сессии не идут
            acc["ctx"] = self.session_ctx = claude.context_of(u)

    def _flush_usage(self, kind: str) -> None:
        use, self._turn_use = self._turn_use or {}, {}
        add = getattr(self.store, "add_usage", None)
        if add is None or not use:
            return
        for model, u in use.items():
            add(kind, model, u["requests"], u["inp"], u["cw"], u["cr"], u["out"], u["ctx"])
        self.store.set("session_ctx", self.session_ctx)
        self._push_usage()

    async def _refresh_quota(self):
        if self.quota_monitor and await self.quota_monitor.refresh() and not self.stopping:
            self._push_usage()

    async def _quota_loop(self):
        # В скрытом окне опрос не нужен. Телефон запрашивает данные при просмотре «Сейчас».
        while not self.stopping:
            if self.view == "chat":
                await self._refresh_quota()
            await asyncio.sleep(5)

    def _push_usage(self) -> None:
        state = self.quota_monitor.snapshot() if self.quota_monitor else None
        text = f"сессия {self.session_ctx // 1000} тыс."
        tip = f"Токенов в контексте текущей сессии · {self.session_ctx:,}".replace(",", " ")
        if state:
            text += " · " + quota.describe(state, short=True)
            tip += "\n" + quota.describe(state)
        self._push({"type": "usage", "session_tokens": self.session_ctx, "text": text,
                    "tip": tip, "quota": state})

    def _note_oneshot(self, kind: str, r: dict) -> None:
        """Расход отдельного вызова claude (нервная система, сон, записка…)."""
        add = getattr(self.store, "add_usage", None)
        for u in (r.get("usage") or []) if add is not None else []:
            add(kind, u["model"], u["requests"], u["inp"], u["cw"], u["cr"], u["out"])

    def usage_text(self) -> str:
        """Фактические лимиты аккаунта и локальная статистика токенов за неделю."""
        def total_tokens(row):
            return sum(row[k] for k in ("inp", "cw", "cr", "out"))

        def k(n):
            return f"{n:,}".replace(",", " ")

        soft = int(self.prefs.get("session_soft_tokens", 0))
        hard = int(self.prefs.get("session_hard_tokens", 0))
        started = self.store.get("session_started")
        lines = [f"Сессия разговора: контекст {k(self.session_ctx)} токенов "
                 f"(смена после {k(soft)} в паузе, после {k(hard)} — почти сразу)"
                 + (f", начата {datetime.fromtimestamp(started):%d.%m %H:%M}." if started else ".")]
        day0 = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        names = {"chat": "разговор", "deep": "глубокое мышление", "initiative": "пишет первой",
                 "duty": "дежурство", "workshop": "разработка модулей (архив)", "nerves": "нервная система",
                 "sleep": "сон", "review": "ревью модуля (архив)", "handoff": "записка-передача",
                 "presence": "проверка кадра", "tidy": "уборка памяти", "inner": "прежние фоновые занятия",
                 "followup": "дописки", autorun.SOURCE: "авторежим"}
        if self.quota_monitor:
            lines += ["", quota.describe(self.quota_monitor.snapshot())]
        lines += ["", "Локальные токены Хизер с учётом кэша"]
        header = len(lines)
        for back in range(0, 7):
            lo, hi = day0 - back * 86400, day0 - (back - 1) * 86400
            rows = self.store.usage_since(lo, hi)
            if not rows:
                continue
            total = sum(total_tokens(r) for r in rows)
            lines.append("")
            lines.append(f"{'Сегодня' if back == 0 else datetime.fromtimestamp(lo).strftime('%d.%m')}"
                         f" · {k(total)}")
            for r in sorted(rows, key=total_tokens, reverse=True):
                model = r["model"].replace("claude-", "")
                lines.append(f"  {names.get(r['kind'], r['kind'])} ({model}): {r['turns']} раз, "
                             f"всего {k(total_tokens(r))}, вход {k(r['inp'])}, чтение кэша {k(r['cr'])}, "
                             f"запись кэша {k(r['cw'])}, выход {k(r['out'])}")
        if len(lines) == header:
            lines.append("Расход пока не записан (учёт ведётся с этой версии).")
        return "\n".join(lines)
