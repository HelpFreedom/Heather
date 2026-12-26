from dataclasses import replace
from unittest import IsolatedAsyncioTestCase

from heather.memory_engine.knowledge import edge
from heather.memory_engine.retrieval import Retriever
from heather.memory_engine.search import Lexicon, Policy, Record, facets


QUESTION = "Что проверяли на первом стенде перед сеансом и почему остановили калибровку?"


def note(key, title, text):
    return Record(key, "note", title, text, "Синтетический стенд", attributes=facets(f"{title}\n{text}"))


class GraphFocusTest(IsolatedAsyncioTestCase):
    def setUp(self):
        self.seed = note("seed", "Первый стенд", "Перед сеансом на первом стенде проверяли изоляцию корпуса.")
        self.target = note("target", "Сбой наладки", "Причина остановки калибровки — перегрев вентилятора.")
        self.link = edge(self.seed, self.target, "extends", "fixture", "verified", "Журнал эксперимента")
        self.records = {"seed": self.seed, "target": self.target}

    async def search(self, query=QUESTION, *, edges=(), records=None, requested="deep", limit=3, policy=None,
                     focused=True):
        records = self.records if records is None else records

        async def light(*_):
            return {"seed": .9}

        return await Retriever(policy).run(query, records, Lexicon(records), kinds={"note"}, purpose="recall",
                                           requested=requested, edges=edges, limit=limit, light=light,
                                           recall_selection_v2=True, recall_exact_facts=True, graph_focus_only=focused)

    async def test_only_one_verified_neighbour_adds_the_second_part(self):
        extra = note("extra", "Резервная наладка", "Причина отмены калибровки — разрыв кабеля.")
        onward = note("onward", "Отчёт о практике", "Сведения из вспомогательного журнала.")
        end_to_end = [self.link, edge(self.seed, extra, "extends", "fixture", "verified", "Журнал"),
                      edge(self.target, onward, "extends", "fixture", "verified", "Приложение")]
        records = {**self.records, "extra": extra, "onward": onward}
        before = await self.search(records=records)
        after = await self.search(records=records, edges=end_to_end)
        self.assertEqual([item["id"] for item in before.selection.items], ["seed"])
        picked = after.selection.items
        self.assertEqual(picked[0], before.selection.items[0])
        self.assertEqual(len(picked), 2)
        self.assertIn(picked[1]["id"], {"target", "extra"})
        self.assertEqual(after.metrics["selected_channels"]["graph"], 1)

    async def test_short_or_automatic_request_uses_independent_hits(self):
        short = "Что проверяли на первом стенде перед сеансом?"
        with_edge = await self.search(short, edges=(self.link,))
        self.assertEqual(with_edge.selection.items, (await self.search(short)).selection.items)
        automatic = await self.search(edges=(self.link,), requested="auto")
        self.assertEqual(automatic.selection.items, (await self.search(requested="auto")).selection.items)
        limited = await self.search(edges=(self.link,), limit=1)
        self.assertEqual(limited.selection.items, (await self.search(limit=1)).selection.items)

    async def test_compound_storage_question_retains_relevant_location(self):
        query = ("Как перед сеансом проверяли изоляцию на первом стенде "
                 "и в какой папке сохранили акт допуска?")
        target = note("target", "После испытания", "Допуск хранится в папке «Янтарь».")
        records = {**self.records, "target": target}
        before = await self.search(query, records=records)
        after = await self.search(query, records=records,
                                  edges=(edge(self.seed, target, "extends", "fixture", "verified", "Акт"),))
        self.assertEqual([item["id"] for item in before.selection.items], ["seed"])
        self.assertEqual([item["id"] for item in after.selection.items], ["seed", "target"])
        self.assertIn("в папке «Янтарь»", after.selection.items[1]["text"])

    async def test_blocks_other_date_wrong_type_unverified_and_edited_edges(self):
        seed = note("seed", "Стенд 2026-11-22", self.seed.text)
        old_target = note("target", "Прежний сбой 2026-11-20", self.target.text)
        query = QUESTION.rstrip("?") + " 2026-11-22?"
        dated = await self.search(query, records={"seed": seed, "target": old_target},
                                  edges=(edge(seed, old_target, "extends", "fixture", "verified", "Журнал"),))
        self.assertEqual([item["id"] for item in dated.selection.items], ["seed"])
        for modified in ({"status": "proposed"}, {"kind": "related_to"}, {"target_digest": "expired"}):
            with self.subTest(modified=modified):
                result = await self.search(edges=({**self.link, **modified},))
                self.assertEqual([item["id"] for item in result.selection.items], ["seed"])
        removed = await self.search(records={"seed": self.seed}, edges=(self.link,))
        self.assertEqual([item["id"] for item in removed.selection.items], ["seed"])

    async def test_preserves_old_context_if_the_neighbour_cannot_be_fitted(self):
        seed = replace(self.seed, text=self.seed.text + " Дополнение о стенде." * 21)
        target = replace(self.target, text="Общий раздел справочника. " * 19 + self.target.text)
        records = {"seed": seed, "target": target}
        policy = Policy(deep_budget=1500)
        before = await self.search(records=records, policy=policy)
        after = await self.search(records=records, policy=policy,
                                  edges=(edge(seed, target, "requires", "fixture", "verified", "Журнал"),))
        self.assertEqual(before.selection.items, after.selection.items)
        self.assertLessEqual(after.selection.bytes, 1500)

    async def test_missing_requested_field_gets_no_graph_evidence(self):
        result = await self.search("Какой артикул у нашего стенда и почему остановили калибровку?",
                                   edges=(self.link,))
        self.assertEqual(result.selection.items, [])

    async def test_named_second_subject_has_to_match_the_visible_excerpt(self):
        query = QUESTION.rstrip("?") + " устройства «Южный свет»?"
        wrong_subject = await self.search(query, edges=(self.link,))
        self.assertEqual([item["id"] for item in wrong_subject.selection.items], ["seed"])
