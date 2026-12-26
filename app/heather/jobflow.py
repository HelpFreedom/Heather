"""Граница между диалогом и работой в фоне. Только владелец создаёт и возобновляет дела."""
from __future__ import annotations

from . import intent, session_activity


class JobFlow:
    def __init__(self, auto):
        self.auto = auto
        self.result_id = None
        self.review_reason = ""
        self.clarification = None
        self.switching = False

    @property
    def log(self):
        return getattr(self.auto.core.store, "work", None)

    def active(self):
        mid = self.auto.task_id
        if not mid or not self.log:
            return None
        return mid if self.log.details(mid) else None

    def load(self, mid):
        row = self.log.details(mid)
        if not row or row["status"] not in ("active", "running"):
            return False
        a = self.auto
        self.result_id = None
        a.task_id = mid
        # В конце длинного задания могут быть условия и запреты владельца.
        a.task = row["goal"]
        a.next_step = row["next_step"]
        a.stalls, a.last_error, a.last_fp = 0, "", None
        a._recent_attempts = []
        return True

    def take_next(self):
        if self.log:
            mid = self.log.claim()
            return bool(mid and self.load(mid))
        return False

    def start(self, last, resume):
        a = self.auto
        if not self.log:
            return
        a.task, a.task_id = "", None
        waiting = self.log.jobs(1)
        if waiting:
            first = waiting[0]
            mid = self.log.claim(first["mid"], resume=resume == first["mid"])
            if mid:
                self.load(mid)
            return
        if (last and not last.get("attachments") and last.get("source") != "voice_unsure"
                and last["id"] not in session_activity.rejected_ids(a.core.store)
                and intent.classify(last["text"]) in ("job", "queue")
                and not self.log.answered(last["id"]) and self.log.enqueue(last["id"])):
            self.take_next()

    def prioritize(self, resume=None):
        """Смена цели только между ходами. Авторежим остаётся под управлением владельца."""
        a = self.auto
        if not a.on or self.active():
            return False
        if a.running:
            if resume is not None or self.switching:
                return False
            self.switching = True
            a.interrupted = "owner"
            a.core.abort_auto_turn()
            return True
        mid = self.log.claim(resume, resume=resume is not None)
        if not mid:
            return False
        study = a.managed_study()
        if study is not None:
            a._study_epoch += 1
            study.cancel_autorun_step()
        elif a.waiting_for_job and a.core.study is not None:
            a.core.study.cancel_step()
        self.load(mid)
        a._pending = None
        a.cut = ""
        if a.paused == "после твоего сообщения":
            a.paused_until, a.paused = 0, ""
        a._continue(a.step_clock())
        return True

    def receive(self, text, mid, *, eligible=True):
        """Локальная квитанция вместо повторного выполнения того же поручения в чате."""
        a = self.auto
        pending, self.clarification = self.clarification, None
        if not self.log or not mid or not eligible:
            return ""
        kind = intent.classify(text)
        active = self.active() if a.on else None
        if kind == "job" and a.on and (study := a.managed_study()) is not None:
            if intent.continues_study(text, study.state()):
                return ""
        if pending and (choice := intent.choice(text)):
            goal, original, expires = pending
            if (goal != active or a.step_clock() > expires or not a.core.store.message(original)
                    or original in session_activity.rejected_ids(a.core.store)):
                return "Ситуация уже изменилась. Повтори, пожалуйста, что нужно сделать."
            if choice == "keep":
                return "Оставила поручение без изменений."
            kind, mid = choice, original
        if kind == "clarify" and active:
            self.clarification = active, mid, a.step_clock() + 300
            return ("Это уточнение текущего поручения или отдельное дело? "
                    "Ответь «К текущему», «В очередь» или «Не меняй».")
        if kind == "queue" or (kind == "job" and a.on):
            if not self.log.enqueue(mid):
                return "Повторно это поручение не добавляла."
            if a.on and not active:
                self.prioritize()
            a.push()
            if self.active() == mid or (self.switching and self.log.jobs(1)[0]["mid"] == mid):
                return "Приняла поручение. Продолжу в авторежиме."
            if a.on and (self.active() or self.switching):
                return "Добавила в очередь. Возьмусь после текущего дела."
            return "Добавила в очередь. Запусти первое поручение с компьютера в разделе «Сейчас»."
        if kind == "revise" and (target := intent.paused_revision(text)) is not None and (target or not active):
            paused = self.log.paused_jobs()
            if not target and len(paused) > 1:
                return "Укажи номер из раздела «Сейчас», например «Уточнение к поручению №%d: …»." % paused[0]
            if not target and paused:
                target = paused[0]
            if target:
                if target not in paused or not self.log.revise(target, mid, paused=True):
                    return "Такого поручения на паузе нет. Проверь номер в разделе «Сейчас»."
                a.push()
                return f"Уточнение записано в поручение №{target}. Оно остаётся на паузе."
        if not a.on:
            return ""
        if kind == "revise" and active:
            if not self.log.revise(active, mid) or not self.load(active):
                return "Состояние изменилось. Проверь текущее поручение."
            a.on_user("", mid)
            return "Учла уточнение в текущем поручении. Следующий шаг пересмотрю."
        return ""

    def checkpoint(self, status, why=""):
        mid = self.active()
        if mid:
            return self.log.change(mid, status, reason=why, step=self.auto.next_step,
                                   result=self.result_id)
        return True

    def control(self, operation, mid):
        if type(mid) is not int or not 0 < mid < 2**63 or not self.log:
            return False
        a = self.auto
        row = self.log.details(mid)
        if not row:
            return False
        if operation == "cancel" and row["status"] == "queued":
            return self.log.change(mid, "cancelled", expected="queued")
        if operation == "resume":
            if a.running or self.log.waiting(mid) or row["status"] not in ("queued", "paused", "check"):
                return False
            head = self.log.jobs(1)
            if not head or head[0]["mid"] != mid:
                return False
            return self.prioritize(mid) if a.on else a.enable(resume=mid)["ok"]
        if operation == "pause" and self.active() == mid and a.on:
            a.disable("приостановлено владельцем")
            return True
        if operation == "cancel" and row["status"] in ("paused", "check", "active", "running"):
            if a.on and self.active() == mid:
                a.disable("отменено владельцем")
            return self.log.change(mid, "cancelled")
        return False
