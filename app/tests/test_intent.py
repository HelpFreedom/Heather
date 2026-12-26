"""Намерение, эталон, подготовка инструмента и видимый результат без реальных заказов."""
import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from heather import (behavior_rules as rules, config, decisions, frame_spec,
                     journal, outcomes, portrait, session_activity)
from heather.store import Store
from tests.fakecore import make_core


DRAW = "mcp__mod_image_gen__generate_image"
MUSIC = "mcp__mod_music_player__music_play"
TIMER = "mcp__mod_heather_timers__set_timer"
SAVE = "mcp__heather__remember_behavior"
PROMPT = "Scene: garden. Subject: silver helmet. Pose: standing. Clothing: coat. Style: portrait."
BASE = {"prompt": PROMPT, "model": "model-1", "aspect": "2:3"}
NAME = "20261212-120000-aaaa.png"


def complete(ev, name, args, *, failure=False, **kw):
    key = "k" + str(len(ev.calls))
    ev.observe(dict(kind="tool", name=name, id=key, final=True, input=args))
    ev.observe(dict(kind="tool_result", name=name, id=key, error=failure, **kw))


class Intent(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = Store(self.home / "test.db")
        self.addCleanup(self.db._db.close)
        self.enterContext(patch.object(config, "HOME", self.home))
        self.registry = rules.Registry(self.home / "state")
        self.core = make_core(behavior=self.registry, store=self.db, screen_locked=False, voice_src=None)
        for directory in ("memory", "media", "tmp/gen", "modules/image-gen", "state"):
            (self.home / directory).mkdir(parents=True, exist_ok=True)
        (self.home / "modules/image-gen/config.json").write_text('{"model":"model-1"}')
        (self.home / "memory/image-prompts.md").write_text("**Эталон одетого канона (пример) — `media/ref.png`")
        (self.home / "media/ref.json").write_text(json.dumps(dict(BASE, file="ref.png")))

    def say(self, text, role="user", **kwargs):
        return self.db.add_message(role, text, **kwargs)["id"]

    def ask(self, text, **kwargs):
        mid = self.say(text, **kwargs)
        hint, plan, _ = self.core._turn_context(text, "chat", mid)
        return hint, plan

    def frame(self, mid, prompt=PROMPT, name=NAME):
        (self.home / "tmp/gen" / Path(name).with_suffix(".json")).write_text(
            json.dumps(dict(BASE, file=name, prompt=prompt)))
        ev = outcomes.Evidence(self.db.work, str(mid), mid)
        complete(ev, DRAW, dict(BASE, prompt=prompt), image_names=[name])
        self.say("Кадр", "heather", attachments=[{"name":name, "mime":"image/png", "path":"media/" + name}])

    def test_sequence(self):
        start = "Сделай своё фото в зелёной куртке. По одному."
        for query in (start, "Пробуй разные.", "Начни сейчас", "Пробуй еще"):
            hint, plan = self.ask(query)
            self.assertIn(start, hint)
            self.assertIn("media/ref.json", hint)
            self.assertNotIn("silver helmet", hint)
            self.assertTrue(plan.ordered)
            self.assertFalse(plan.personal or plan.denied)
            self.assertEqual(plan.maximum, 1)
        self.frame(self.db.last_message("user")["id"], PROMPT.replace("coat", "jacket").replace("garden", "park"))
        for q in ("Почему образ не по канону?",
                  "Почему ты отошла от канона?"):
            hint, plan = self.ask(q)
            self.assertTrue(plan.denied)
            self.assertIn("сцена, одежда", hint)
            self.assertIn("Модель та же", hint)
            self.assertIn(start, hint)
            with self.assertRaises(ValueError):
                plan.reserve({"frames": ["a"*64]})
        for q in ("Пробуй ещё", "Перерисуй"):
            hint, plan = self.ask(q)
            self.assertIn(start, hint)
            self.assertFalse(plan.denied)
            self.assertTrue(plan.portrait.feedback)
            self.assertEqual(plan.maximum, 1)

    def test_stop_change_and_subject(self):
        self.say("Сделай своё фото")
        self.assertFalse(self.ask("Ещё одну песню")[1].relevant)
        self.assertIsNone(self.ask("Попробуй ещё")[1].portrait)
        self.say("Сделай свое фото")
        self.assertTrue(self.ask("Стоп")[1].denied)
        self.assertFalse(self.ask("Попробуй ещё")[1].previous)
        self.assertIsNone(self.ask("Нарисуй портрет кота")[1].portrait)
        self.assertIsNone(self.ask("Хизер, нарисуй кота")[1].portrait)
        self.assertIsNone(self.ask("Сделай фото только сада")[1].portrait)
        self.assertTrue(self.ask("Не делай фото")[1].denied)
        self.assertTrue(self.ask("Покажи себя")[1].portrait)
        self.assertTrue(self.ask("Сфотографируйся")[1].portrait)
        self.assertTrue(self.ask("Покажи вчерашнее фото")[1].denied)
        self.assertTrue(self.ask("Тут не ты. Попробуй ещё.")[1].feedback)
        self.assertFalse(self.ask("Тут не ты. Перерисуй.")[1].denied)

    def test_dont_cross_uncertain_filtered_or_expired_input(self):
        goal = "Сделай своё фото"
        self.say(goal, ts=time.time()-15000)
        self.assertFalse(self.ask("Ещё")[1].previous)
        self.say(goal)
        self.assertTrue(self.ask("Начни", source="voice_unsure")[1].denied)
        self.assertFalse(self.ask("Пробуй ещё")[1].previous)
        mid = self.say(goal)
        bad = self.say("Ещё")
        self.db.set(session_activity.REJECTED_IDS_KEY, [bad])
        self.assertFalse(self.ask("Давай ещё")[1].previous)
        self.db.set(session_activity.RECOVERY_IDS_KEY, [mid])
        self.db.set(session_activity.FILTERED_MID_KEY, bad)
        self.assertFalse(self.ask("Ещё")[1].previous)
        self.say(goal, attachments=[{"mime":"image/png", "name":NAME}])
        self.assertFalse(self.ask("Пробуй ещё")[1].previous)

    def test_recognizable_and_deliberate_variations(self):
        p = self.ask("Сделай своё фото")[1].portrait
        other = frame_spec.frames(dict(BASE, prompt=PROMPT.replace("silver helmet", "bronze helmet")))
        scene = frame_spec.frames(dict(BASE, prompt=PROMPT.replace("garden", "city").replace("coat", "jacket")))
        self.assertFalse(p.check(scene))
        self.assertTrue(p.check(other))
        self.assertFalse(p.check(other, experiment=True))
        self.assertTrue(p.check(frame_spec.frames({"prompt":PROMPT + " Subject: robot."})))
        self.assertFalse(self.ask("Сделай своё фото, измени внешность")[1].portrait.check(other))
        p = self.ask("Тут не ты. Перерисуй.")[1].portrait
        self.assertTrue(p.check(scene))
        self.assertFalse(p.check(scene, experiment=True))

    def test_one_detail_uses_last_actual_frame(self):
        mid = self.say("Нарисуй себя в саду")
        previous = PROMPT.replace("garden", "city")
        self.frame(mid, previous)
        p = self.ask("Замени только одежду")[1].portrait
        self.assertTrue(p.only)
        self.assertIn("tmp/gen/", p.hint())
        self.assertFalse(p.check(frame_spec.frames(dict(BASE, model=None, prompt=previous.replace("coat", "shirt")))))
        for args in (dict(BASE, prompt=PROMPT.replace("coat", "shirt")), BASE, dict(BASE, model="other")):
            self.assertTrue(p.check(frame_spec.frames(args), experiment=True))
        mid = self.say("Нарисуй кота")
        self.frame(mid, "Cat on a chair.")
        p = self.ask("Поменяй только фон")[1].portrait
        self.assertFalse(p.reference)
        self.assertNotIn("media/ref", p.hint())
        self.assertFalse(p.check(frame_spec.frames(dict(BASE, prompt="Cat on a chair by a window."))))
        self.assertTrue(p.check(frame_spec.frames(dict(BASE, prompt="Cat in garden.", model="other"))))

    def test_ordinary_subject_is_not_replaced_by_canon(self):
        mid = self.say("Сделай фото кота")
        self.frame(mid, PROMPT.replace("silver helmet", "cat"))
        _, plan = self.ask("Поменяй только фон")
        p = plan.portrait
        self.assertFalse(p.reference)
        change = PROMPT.replace("silver helmet", "cat").replace("garden", "field")
        self.assertFalse(p.check(frame_spec.frames(dict(BASE, prompt=change))))
        self.assertTrue(p.check(frame_spec.frames(BASE)))
        self.assertIn("предыдущим кадром", p.describe(frame_spec.fingerprint(dict(BASE, prompt=change))))

    def test_direct_request_overrides_experiment(self):
        p = self.ask("Нарисуй себя, но не меняй лицо")[1].portrait
        change = frame_spec.frames(dict(BASE, prompt=PROMPT.replace("silver helmet", "bronze helmet")))
        self.assertTrue(p.check(change, experiment=True))
        p = self.ask("Тут другое лицо. Перерисуй.")[1].portrait
        self.assertFalse(p.experiment)
        self.assertTrue(p.check(change))

    def test_untrusted_or_missing_reference(self):
        ref = self.home / "media/ref.json"
        ref.rename(self.home / "other.json")
        ref.symlink_to(self.home / "other.json")
        self.assertFalse(portrait.reference(self.home)[1])
        self.assertFalse(portrait.generated(self.home, "../../other.png"))
        ref.unlink()
        ref.write_text(json.dumps(dict(BASE, file="other.png")))
        self.assertFalse(portrait.reference(self.home)[1])
        ref.write_text("[]")
        self.assertFalse(portrait.reference(self.home)[1])
        self.assertTrue(self.ask("Сделай своё фото, измени только фон")[1].portrait.check(frame_spec.frames(BASE)))

    def test_linked_lesson_and_deletion(self):
        mids = []
        for i in range(2):
            mid = self.say("Сделай своё фото")
            self.frame(mid)
            mids.append(self.say("Тут не ты. Промт не по канону."))
        self.assertEqual(len(journal.lessons(self.db, None, tool=DRAW)), 1)
        self.assertIn("— 2", journal.lessons(self.db, None, tool=DRAW)[0])
        self.assertFalse(journal.lessons(self.db, None, tool=MUSIC))
        self.db.update_message_text(mids[1], "Всё подошло")
        self.assertIn("— 1", journal.lessons(self.db, None, tool=DRAW)[0])
        self.db.delete_message(mids[0])
        self.assertFalse(journal.lessons(self.db, None, tool=DRAW))

    def test_cross_module_checks(self):
        self.say("Поставь таймер на 20 минут")
        self.say("Начни сейчас")
        _, plan = self.ask("Пробуй ещё")
        d = decisions.Decision("Пробуй ещё", plan, outcomes.Evidence())
        self.assertTrue(d.before(TIMER, 10))
        self.assertFalse(d.before(TIMER, 20))
        self.registry.remember("Учитывай настроение при выборе музыки", "owner")
        self.assertIn("настроение", d.hints(MUSIC, self.registry, self.db))
        self.assertNotIn("настроение", d.hints(TIMER, self.registry, self.db))
        self.assertFalse(d.hints(MUSIC, self.registry, self.db))

    async def test_real_hook_then_payment_boundary(self):
        server = await asyncio.start_unix_server(self.core._ctl_conn, self.home / "s")
        self.addCleanup(server.close)
        core = self.core
        core.turn_source = "chat"
        _, plan = self.ask("Сделай своё фото")
        core.drawing_plan = plan
        core.turn_evidence = ev = outcomes.Evidence(self.db.work, "test", self.db.last_message("user")["id"])
        core.decision = decisions.Decision("Сделай своё фото", plan, ev)

        async def hook(args):
            proc = await asyncio.create_subprocess_exec(sys.executable, "-I", str(config.GUARD),
                env={**os.environ, "HEATHER_SOCKET":str(self.home / "s"), "HEATHER_ROLE":"chat"},
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            out, err = await proc.communicate(json.dumps({"tool_name": DRAW, "tool_input": args}).encode())
            return proc.returncode, out.decode(), err.decode()

        async with core.turn_lock:
            wrong = dict(BASE, prompt=PROMPT.replace("silver helmet", "bronze helmet"))
            code, out, err = await hook(wrong)
            self.assertEqual(code, 2, (out, err))
            self.assertIn("Локальная проверка", err)
            self.assertEqual(plan.used, 0)
            self.assertFalse((await core._ctl(dict(op="drawing", frames=["f"*64])))["ok"])
            code, out, err = await hook(BASE)
            self.assertEqual(code, 0, err)
            self.assertIn("additionalContext", json.loads(out)["hookSpecificOutput"])
            self.assertNotIn("silver helmet", out)
            ev.observe(dict(kind="tool", name=DRAW, input=BASE, id="yes"))
            req = dict(op="drawing", frames=list(next(iter(ev.frames))))
            self.assertTrue((await core._ctl(req))["ok"])
            self.assertFalse((await core._ctl(req))["ok"])
            self.assertEqual(plan.used, 1)

    async def test_draft_and_voice_wait_for_checked_claims(self):
        answer = "Я уже записала себе правило. Проверила всё."
        core = self.core
        core.mode = "both"
        spoken = []

        class Speech:
            def feed(self, text):
                spoken.append(text)

            def finish(self):
                pass

        class Chat:
            session_id = "session"

            async def turn(self, _):
                for fragment in ("Я уже зап", "Я уже записала", "Я уже записала себе", answer):
                    yield dict(kind="delta", text=fragment)
                yield dict(kind="text", text=answer)

        async def ensure():
            return Chat()

        core.voice.begin = lambda **_: Speech()
        core._ensure_chat = ensure
        await core.user_message("Что получилось?", [])
        shown = core.store.last_message("heather")["text"]
        self.assertIn("не подтверждена", shown)
        self.assertIn("проверки", shown)
        self.assertEqual(spoken[-1], shown)
        drafts = [e["text"] for e in core.ui.pushed if e["type"] == "delta"]
        for msg in drafts + spoken:
            self.assertNotIn("записала", msg)
            self.assertNotIn("Проверила", msg)

    def test_separate_publications_cannot_borrow_a_previous_save(self):
        old = self.core.turn_evidence = outcomes.Evidence()
        old.remembered = True
        self.core.publish_auto_log("Записала себе правило.")
        self.assertNotIn("Записала", self.db.last_message("heather")["text"])
        self.assertNotIn("Проверила", self.core._verified_output("Проверила.", "chat", in_turn=False))
        inline = outcomes.Evidence().check("[img:tmp/gen/a.png|Записала себе правило.]")
        self.assertTrue(inline.startswith("[img:tmp/gen/a.png|"))
        self.assertNotIn("Записала", inline)

    def test_actual_differences_and_proof_of_save(self):
        base = self.say("Сделай свое фото в пальто")
        self.frame(base)
        _, plan = self.ask("Тут не ты. Перерисуй.")
        ev = outcomes.Evidence()
        ev.portrait = plan.portrait
        second = PROMPT.replace("coat", "shirt").replace("standing", "sitting").replace("garden", "park")
        late = "20261212-121200-aaaa.png"
        (self.home / "tmp/gen" / Path(late).with_suffix(".json")).write_text(
            json.dumps(dict(BASE, file=late, prompt=second)))
        complete(ev, DRAW, BASE, image_names=[late])
        ev.verify_files()
        text = "Взяла дословно от эталона, поменяла только цвет фона. [img:tmp/gen/a.png]"
        result = ev.check(text)
        self.assertIn("сцена, поза, одежда", result)
        self.assertIn("Модель та же", result)
        self.assertNotIn("дословно", result)
        self.assertIn("[img:tmp/gen/a.png]", result)
        self.assertNotIn("Проверила лицо", ev.check("Проверила лицо."))
        self.assertNotIn("записала себе", ev.check("Исправила во втором кадре и записала себе правило."))
        complete(ev, SAVE, {})
        self.assertIn("записала себе", ev.check("Запрос исправила и записала себе правило."))

    def test_lesson_not_copied_to_other_modules_or_rejected_input(self):
        mid = self.say("Включи музыку")
        ev = outcomes.Evidence(self.db.work, "other", mid)
        complete(ev, MUSIC, {}, failure=True)
        self.say("Ошибка.", "heather")
        remark = self.say("Почему ты опять включила музыку?")
        self.assertIn("ошибка выполнения", journal.lessons(self.db, None, tool=MUSIC)[0])
        self.assertFalse(journal.lessons(self.db, None, tool=DRAW))
        self.db.set(session_activity.REJECTED_IDS_KEY, [remark])
        self.assertFalse(journal.lessons(self.db, None, tool=MUSIC))

    def test_follow_up_preserves_reason_not_arguments(self):
        mid = self.say("Сделай своё фото")
        ev = outcomes.Evidence(self.db.work, "local", mid)
        complete(ev, DRAW, BASE, failure=True, text="Локальная проверка до отправки. Текст личного запроса")
        hint, plan = self.ask("Пробуй ещё")
        self.assertIn(journal.LOCAL_HOLD, hint)
        self.assertNotIn("Текст личного запроса", hint)
        self.assertNotIn("garden", hint)
        self.assertFalse(plan.denied)
        self.assertNotIn(journal.LOCAL_HOLD, self.ask("Включи музыку")[0])

    def test_reindex_is_repeatable(self):
        mid = self.say("Тут не ты.")
        self.db._db.execute("DELETE FROM memories")
        self.db._db.execute("UPDATE journal_version SET version=1")
        journal.migrate(self.db._db)
        journal.migrate(self.db._db)
        rows = self.db._db.execute("SELECT kind,topic FROM memories WHERE mid=?", (mid,)).fetchall()
        self.assertEqual([tuple(row) for row in rows], [("correction","рисунок")])


class Proof(unittest.TestCase):
    def test_unsuccessful_unrelated_and_real_actions(self):
        ev = outcomes.Evidence()
        complete(ev, "Write", {"file_path":"tmp/something.md"})
        complete(ev, SAVE, {}, failure=True)
        complete(ev, "Read", {"file_path":"memory/lessons.md"}, failure=True)
        self.assertNotIn("Записала", ev.check("Записала себе правило."))
        self.assertNotIn("Проверила", ev.check("Проверила."))
        complete(ev, "Edit", {"file_path":"memory/lessons.md"})
        complete(ev, "Read", {"file_path":"memory/lessons.md"})
        self.assertEqual(ev.check("Проверила. Записала себе."), "Проверила. Записала себе.")
        self.assertNotIn("Сверила", ev.check("Сверила с эталоном."))
        self.assertNotIn("только", ev.check("Я изменила только одну деталь."))
        ev = outcomes.Evidence()
        ev.remembered = True
        self.assertEqual(ev.check("Записала себе."), "Записала себе.")

    def test_no_history_negation_or_quotation_rewrite(self):
        for text in ("Я не записала себе правило.", "Я бы проверила.", "А ты проверила?",
                     "Вчера я записала себе урок.", "Он сказал «проверила».", "Она исправила ошибку.",
                     "Запиши себе пример `проверила`",
                     "Я ещё не проверила.", "Я не меняла ничего.", "Только что встретила друга."):
            self.assertEqual(outcomes.Evidence().check(text), text)

    def test_failure_attribution(self):
        ev = outcomes.Evidence()
        complete(ev, DRAW, BASE, failure=True, text="Локальная проверка до отправки. Нужен один кадр.")
        self.assertIn("локальной", ev.check("Модерация отклонила запрос."))
        self.assertEqual(ev.check("Это не модерация."), "Это не модерация.")
        ev.image_reserved = True
        complete(ev, DRAW, BASE, failure=True, text="Модерация отклонила описание.")
        self.assertEqual(ev.check("Модерация отклонила запрос."), "Модерация отклонила запрос.")

    def test_local_failure_then_success_is_confirmed_but_paid_failure_remains(self):
        ev = outcomes.Evidence()
        complete(ev, DRAW, BASE, failure=True, text="Локальная проверка до отправки. Нужен один кадр.")
        self.assertTrue(ev.failed_action)
        complete(ev, DRAW, BASE, image_names=[NAME])
        self.assertEqual(ev.state["image"], "ok")
        self.assertEqual(ev.check("Нарисовала."), "Нарисовала.")
        complete(ev, DRAW, BASE, failure=True, text="Сбой сети")
        self.assertEqual(ev.state["image"], "partial")
        self.assertNotIn("Нарисовала", ev.check("Нарисовала."))
        ev = outcomes.Evidence()
        complete(ev, DRAW, BASE, failure=True, text="Сбой сети")
        self.assertNotIn("Модерация", ev.check("Модерация отклонила описание."))

    def test_no_raw_descriptions_in_frame_control(self):
        args = {"scene": "Scene: secret garden.", "images": json.dumps(
            [{"prompt":"Subject: silver helmet."}, {"prompt":"Subject: other hair.", "seed":123}])}
        frames = frame_spec.frames(args)
        self.assertNotIn("garden", str(frames))
        self.assertNotIn("hair", str(frames))
        self.assertNotEqual(frames[0]["identity"], frames[1]["identity"])
        self.assertEqual(frames[0]["signature"], frame_spec.digest(
            ["Scene: secret garden.\nSubject: silver helmet.", "1:1", None, None]))
