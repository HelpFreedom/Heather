import math
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase

from heather.memory import Entry, Memory
from heather.memory_engine.knowledge import edge, study_context_edges
from heather.memory_engine.repository import Repository
from heather.memory_engine.search import Lexicon, Record, facets
from heather.memory_engine.service import Engine
from heather.memory_engine.study_links import maintain
from heather.store import Store


URL = "https://example.org/reference/"
QUOTE = "В проверенной записи описана независимая калибровка."


class StudyLinksTest(IsolatedAsyncioTestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = Store(Path(temp.name) / "memory.sqlite")
        self.addCleanup(self.store._db.close)
        self.repo = Repository(self.store)
        self.repo.migrate()

    def card(self, key, *, topic=None, **extra):
        card = {"id": key, "question_key": key, "finished": 1, "source": URL,
                "method": "Проверить шкалу", "practice": "Сравнить показания", **extra}
        self.store.finish_study("study", {}, card, topic=topic)

    @staticmethod
    def record(key, kind, text, *, title="Запись", source="fixture", status="unknown", received=1):
        return Record(key, kind, title, text, source, received=received, status=status,
                      attributes=facets(title + " " + text))

    def test_background_links_split_roles_and_respect_exact_version(self):
        lesson = self.record("lesson:new", "lesson", "Калибровка точек гравировки",
                             title="Blender 4.5", source=URL, status="verified")
        note = self.record("note:project", "note", "В проекте Blender 4.5 нужна калибровка гравировки")
        mismatch = self.record("note:old", "note", f"Blender 4.0 калибровка гравировки {URL}")
        diary = self.record("diary:reference", "diary", f"Сверила параметр по источнику {URL}")
        chat = self.record("dialog:unrelated", "chat", "Планируем поездку следом за конференцией")
        others = [self.record(f"note:{i}", "note", "Заметка об аккумуляторе") for i in range(5)]
        records = {r.id: r for r in [lesson, note, mismatch, diary, chat, *others]}
        similarity = {r.id: .1 + i * .01 for i, r in enumerate(others)}
        similarity.update({lesson.id: 1., note.id: .93, mismatch.id: .99, diary.id: .3, chat.id: .97})
        vectors = {key: [x, math.sqrt(1 - x*x)] for key, x in similarity.items()}
        self.repo.synchronize(records, None)
        self.assertEqual(maintain(self.repo, records, Lexicon(records), {"e5": vectors}), 1)
        edges = {edge["target_id"]: edge for edge in self.repo.edges()}
        self.assertEqual({key: val["status"] for key, val in edges.items()}, {note.id: "candidate", diary.id: "candidate"})
        self.assertIn("Общие термины", edges[note.id]["evidence"])
        self.assertEqual(edges[diary.id]["confidence"], "reference")
        self.assertEqual(maintain(self.repo, records, Lexicon(records), {"e5": vectors}), 0)
        records.pop(diary.id)
        self.repo.synchronize(records, None)
        self.assertNotIn(diary.id, {edge["target_id"] for edge in self.repo.edges()})

    def test_new_lesson_moves_ahead_of_previous_checks(self):
        lesson = self.record("lesson:old", "lesson", "Метод калибровки", source=URL)
        note = self.record("note:reference", "note", f"В документации {URL} есть проверка")
        records = {r.id: r for r in (lesson, note)}
        self.repo.synchronize(records, None)
        vectors = {lesson.id: [1, 0], note.id: [1, 0]}
        self.assertEqual(maintain(self.repo, records, Lexicon(records), {"e5": vectors}), 1)
        more = self.record("lesson:recent", "lesson", "Другой этап калибровки", source=URL, received=2)
        records[more.id] = more
        vectors[more.id] = [1, 0]
        self.repo.synchronize(records, None)
        self.assertEqual(maintain(Repository(self.store), records, Lexicon(records), {"e5": vectors}, maximum=1), 1)
        self.assertIn(more.id, {edge["source_id"] for edge in self.repo.edges()})

    async def test_topic_and_outside_neighbour_are_visible_when_selecting_a_lesson(self):
        self.card("first")
        self.card("second", topic_id="topic", topic=("study_topic:topic", {
            "title": "Калибровка шкалы", "claims": ["first", "second"], "open_gaps": [{"gap": "Вторая точка"}],
            "relations": [{"from": "first", "to": "second", "kind": "extends", "reason": "Уточнено условие", "quote": QUOTE}]}))
        core = SimpleNamespace(store=self.store, prefs={"memory_engine": True})
        memory = core.memory = Memory(core)
        second = Entry("lesson:second", "lesson", "Вторая проверка", QUOTE, URL, "branch", 1)
        first = Entry("lesson:first", "lesson", "Первая проверка", QUOTE, URL, "branch", 1)
        note = Entry("note:reference", "note", "Запись проекта", f"Описание и {URL}", "notes.md", "notes", 1)
        memory.entries = {r.id: r for r in (first, second, note)}
        engine = Engine(core)
        records, lexicon = await engine.corpus()
        self.repo.synchronize(records, None)
        vectors = {key: [1, 0] for key in records}
        maintain(self.repo, records, lexicon, {"e5": vectors})
        base = {"nodes": [second.node()], "edges": []}
        graph = await engine.graph_overlay(base, second.id)
        self.assertEqual({node["id"] for node in graph["nodes"]}, set(records))
        found = {edge["kind"]: edge for edge in graph["edges"] if edge["from"] == second.id}
        self.assertEqual(found["extends"]["relationship_status"], "proposed")
        self.assertIn(QUOTE, found["extends"]["reason"])
        self.assertEqual(found["related_to"]["relationship_status"], "candidate")
        changed = {**records, second.id: replace(records[second.id], source="https://example.org/updated/")}
        self.assertFalse(any(edge["origin"] == "study_context" and edge["source_id"] == second.id
                             for edge in engine.edges(changed)))
        legacy = {"from": second.id, "to": note.id, "kind": "semantic", "owner": "confirmed"}
        overlap = await engine.graph_overlay({"nodes": [second.node(), note.node()], "edges": [legacy]}, second.id)
        self.assertIn(legacy, overlap["edges"])
        self.assertFalse(any(rel["kind"] == "related_to" and rel["from"] == second.id for rel in overlap["edges"]))
        self.assertTrue(await engine.review(second.id, note.id, "related_to", found["related_to"]["version"], "dismissed"))
        reviewed = await engine.graph_overlay(base, second.id)
        self.assertNotIn(note.id, {node["id"] for node in reviewed["nodes"]})
        changed_note = replace(records[note.id], text=note.text + " Уточнён текст.")
        refreshed = {**records, note.id: changed_note}
        self.repo.synchronize(refreshed, None)
        candidate = edge(records[second.id], changed_note, "related_to", "study_context", "candidate", "Новый текст.")
        self.assertTrue(self.repo.replace_study_context_edges(records[second.id], [candidate]))
        self.assertTrue(any(rel["kind"] == "related_to" and rel["source_id"] == second.id
                            and rel["status"] == "dismissed" for rel in engine.edges(refreshed)))
        self.assertEqual(memory.detail(second.id)["topic"], {"title": "Калибровка шкалы", "open": ["Вторая точка"],
                                                             "claims": [{"id": first.id, "title": first.title}]})

    def test_only_owner_success_projects_an_application_link(self):
        self.card("card")
        text = "Проверили применимость урока в рабочей задаче."
        self.store.add_message("heather", "Фоновая заметка без отмеченного урока.", source="auto")
        message = self.store.add_message("heather", text, source="auto",
                                         lesson_uses={"card": ("success", "Наблюдение Хизер")})
        self.assertEqual([row["id"] for row in self.store.memory_messages(10)], [message["id"]])
        lesson = self.record("lesson:card", "lesson", "Проверенный урок", status="verified")
        chat = self.record(f"chat:{message['id']}", "chat", text)
        records = {r.id: r for r in (lesson, chat)}
        self.assertEqual(study_context_edges(self.store, records), [])
        self.assertTrue(self.store.study_feedback("card", message["id"], "success"))
        link, = study_context_edges(self.store, records)
        self.assertEqual((link["kind"], link["status"], link["target_id"]), ("applies_to", "verified", chat.id))
        self.store.study_feedback("card", message["id"], None)
        self.assertEqual(study_context_edges(self.store, records), [])
        self.store.add_message("user", "Тест прошёл.")
        link, = study_context_edges(self.store, records)
        self.assertEqual((link["kind"], link["status"]), ("applies_to", "verified"))
        self.assertIn("репликой", link["evidence"])

    def test_shared_public_excerpt_confirms_only_the_source_relation(self):
        text = "Независимая проверка шкалы требует повторного измерения эталонной детали."
        lesson = self.record("lesson:proof", "lesson", "Как откалибровать шкалу",
                             title="Blender 4.5", source=URL, status="verified")
        lesson = replace(lesson, source_evidence=text)
        note = self.record("note:proof", "note", f"План {URL}\n«{text}»")
        bare = self.record("note:bare", "note", f"Источник {URL}")
        background = "Отдельные подробности записи о другой работе. " * 5
        diary = self.record("diary:separate", "diary", f"Ссылка {URL}\n\n{background}«{text}»")
        chat_text = f"Blender 4.0 {URL} {text}"
        redirect_text = f"https://example.net/?next={URL} {text}"
        chat = self.record(f"chat:{self.store.add_message('heather', chat_text)['id']}", "chat", chat_text)
        redirect = self.record(f"chat:{self.store.add_message('heather', redirect_text)['id']}", "chat", redirect_text)
        records = {r.id: r for r in (lesson, note, bare, diary, chat, redirect)}
        self.repo.synchronize(records, None)
        self.assertEqual(maintain(self.repo, records, Lexicon(records), {}), 1)
        core = SimpleNamespace(store=self.store, prefs={"memory_engine": True})
        core.memory = Memory(core)
        engine = Engine(core)
        links = {link["target_id"]: (link["kind"], link["status"]) for link in engine.edges(records)}
        self.assertEqual(links, {note.id: ("related_to", "verified"), diary.id: ("related_to", "candidate")})
        changed = {**records, lesson.id: replace(lesson, source_evidence="Другая выдержка.")}
        links = {link["target_id"]: link["status"] for link in engine.edges(changed)}
        self.assertEqual(links[note.id], "candidate")

    def test_explicit_verdict_applies_to_a_reverse_stored_conflict(self):
        self.card("left")
        self.card("right")
        self.store._db.execute("INSERT INTO study_relations VALUES(?,?,?,?)", ("right", "left", "conflict", "Расхождение"))
        self.assertTrue(self.store.review_memory_link("lesson:left", "lesson:right", "conflict", "stamp", "confirmed"))
        self.assertEqual(self.store.study_link_candidates(2), [])
        self.assertEqual(self.store.study_applicable(["left", "right"]), [])
