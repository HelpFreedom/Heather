"""Consolidation and retrospective measurement of learning methods."""

from __future__ import annotations

import statistics

INTERVAL = 86400
KEY = "study_maintenance"
RELATION_KINDS = {"related", "conflict", "duplicate"}
SCHEMA = {
    "type": "object",
    "required": ["relations", "analysis", "next_question", "probes", "checks"],
    "additionalProperties": False,
    "properties": {
        "analysis": {"type": "string"},
        "next_question": {"type": "string"},
        "relations": {"type": "array", "items": {
            "type": "object", "required": ["first", "second", "kind", "reason"],
            "properties": {k: {"type": "string"} for k in ("first", "second", "kind", "reason")},
            "additionalProperties": False,
        }},
        "probes": {"type": "array", "items": {
            "type": "object", "required": ["query", "expected"],
            "properties": {"query": {"type": "string"}, "expected": {"type": "string"}},
            "additionalProperties": False,
        }},
        "checks": {"type": "array", "items": {
            "type": "object",
            "required": ["first", "second", "kind", "verdict", "reason", "quote_first", "quote_second"],
            "properties": {key: {"type": "string"} for key in
                           ("first", "second", "kind", "verdict", "reason", "quote_first", "quote_second")},
            "additionalProperties": False,
        }},
    },
}
PROMPT = (
    "Сконсолидируй присланные карточки. relations — до 8 связей с полями first, second, kind, "
    "reason. Используй только переданные ID. related — связь методов, conflict — конкретные "
    "несовместимые утверждения об одинаковых условиях, duplicate — тот же самый приём и "
    "проверка, first — более полная запись. В reason укажи совпадение, различие или противоречие. "
    "Различай версии и условия. analysis — какие подходы дают применимые уроки, где не хватает "
    "источников или проверок, на какие числа из observed это опирается. Группы наблюдений "
    "могут различаться по теме и сложности. next_question — один проверяемый вопрос о том, "
    "как улучшить метод исследования, либо пустая строка. probes — до 3 поисковых запросов "
    "к памяти. query — короткий перефраз своими словами, expected — ID урока, который должен "
    "найтись. Придумай запросы без копирования названия и без указания ID в query. "
    "checks — свежая проверка каждой пары из check_candidates. Перечитай обе карточки. "
    "Для conflict сверяй предмет, версию, период и условия, для related — общую область "
    "применения методов. verdict: confirmed, dismissed или uncertain. Для confirmed и dismissed "
    "приведи два дословных фрагмента из finding, method, practice, caveat или evidence, по одному "
    "на карточку, поля quote_first и quote_second. reason объясняет, как эти фрагменты "
    "поддерживают решение. При подтверждении conflict цитируй именно evidence из каждой "
    "карточки с источником. Если версии, даты или условия нельзя сопоставить, выбери uncertain. "
    "Проверяй только пары из check_candidates и сохраняй порядок first и second."
)
CHECK_FIELDS = ("finding", "method", "practice", "caveat", "evidence")


def observed(store, cards: list[dict]) -> dict:
    groups: dict[str, list[dict]] = {"с видео в сводке": [], "без видео в сводке": []}
    totals = {"applied": 0, "success": 0, "errors": 0}
    for card in cards:
        if card.get("research"):
            key = "с видео в сводке" if card["research"].get("videos") else "без видео в сводке"
            groups[key].append(card)
        usage = store.study_usage(card["id"])
        totals["applied"] += usage["applied"]
        totals["success"] += usage["confirmed_success"]
        totals["errors"] += usage["confirmed_errors"]
    rows = {}
    for key, items in groups.items():
        durations = [i["research"]["seconds"] for i in items if i["research"].get("seconds")]
        rows[key] = {"исследований": len(items),
                     "дали приём": sum(bool(c.get("method")) for c in items),
                     "медиана секунд": round(statistics.median(durations)) if durations else None,
                     "проверенных источников": sum(c["research"].get("links", 0) for c in items)}
    return {"поиски": rows, "применения": totals}


def _line(value, cap: int) -> str:
    return " ".join(value.split())[:cap] if isinstance(value, str) else ""


def _equivalent(first: dict, second: dict) -> bool:
    if first.get("practical_trial") or second.get("practical_trial"):
        # Identical instructions can produce two independent observations on different keys or days.
        # Only an actual redelivery of the same trial could represent the same evidence.
        trial_id = (first.get("practical_trial") or {}).get("id")
        return bool(trial_id and trial_id == (second.get("practical_trial") or {}).get("id"))
    for field in ("caveat", "source_date"):
        if _line(first.get(field), 600).casefold() != _line(second.get(field), 600).casefold():
            return False
    practices = [_line(c.get("practice"), 600).casefold().strip(".") for c in (first, second)]
    if not practices[0] or practices[0] != practices[1]:
        return False
    methods = [_line(c.get("method"), 400).casefold().strip(".") for c in (first, second)]
    if not all(methods):
        return False
    if methods[0] == methods[1]:
        return True
    sources = (first.get("source"), second.get("source"))
    words = [set(text.split()) for text in methods]
    overlap = len(words[0] & words[1]) / max(len(words[0] | words[1]), 1)
    return bool(sources[0] and sources[0] == sources[1] and overlap >= .80)


def relations(candidates: list[dict], cards: list[dict]) -> list[tuple]:
    by_id = {card["id"]: card for card in cards}
    rank = {"нет данных": 0, "низкая": 1, "средняя": 2, "высокая": 3}
    result = []
    closed = set()
    seen = set()
    for item in candidates[:8]:
        if not isinstance(item, dict):
            continue
        first, second = _line(item.get("first"), 40), _line(item.get("second"), 40)
        kind, note = _line(item.get("kind"), 20), _line(item.get("reason"), 460)
        pair = frozenset((first, second))
        if (first not in by_id or second not in by_id or first == second
                or kind not in RELATION_KINDS or not note or pair in seen):
            continue
        if kind == "duplicate":
            a, b = by_id[first], by_id[second]
            if (a.get("superseded_by") or b.get("superseded_by") or first in closed or second in closed
                    or rank.get(a.get("confidence"), 0) < rank.get(b.get("confidence"), 0)
                    or not _equivalent(a, b)):
                kind = "related"
            else:
                closed.update(pair)
        if kind != "duplicate":
            first, second = sorted(pair)
        seen.add(pair)
        result.append((first, second, kind, note))
    return result


def link_checks(candidates: list[dict], answers: list[dict], cards: list[dict]) -> list[tuple]:
    fields = ("first", "second", "kind")
    by_pair = {tuple(_line(item.get(key), 40) for key in fields): item
               for item in answers[:len(candidates)] if isinstance(item, dict)}
    by_id = {card["id"]: card for card in cards}
    result = []
    for pair in candidates:
        first, second, kind = key = (pair["first_id"], pair["second_id"], pair["kind"])
        item = by_pair.get(key, {})
        verdict = item.get("verdict")
        reason = _line(item.get("reason"), 280)
        quotes = [_line(item.get(f"quote_{side}"), 180) for side in ("first", "second")]
        needs_sources = kind == "conflict" and verdict == "confirmed"
        quote_fields = ("evidence",) if needs_sources else CHECK_FIELDS
        grounded = all(len(quote) >= 12 and any(
            quote in _line(by_id[cid].get(field), 1800) for field in quote_fields)
            and (not needs_sources or by_id[cid].get("source"))
            for cid, quote in zip((first, second), quotes))
        if verdict in ("confirmed", "dismissed") and reason and grounded:
            result.append((*key, verdict, f"{reason} · «{quotes[0]}» / «{quotes[1]}»"))
        else:
            note = reason if verdict == "uncertain" and reason else "В карточках не нашлось достаточной опоры"
            result.append((*key, "uncertain", note))
    return result


async def maintain(study, state: dict) -> bool:
    """Runs as one study step, sharing its model budget and scheduling gates."""
    store, memory = study.store, getattr(study.core, "memory", None)
    if memory is None:
        return False
    last = store.get(KEY, {})
    now = study.clock()
    if now - last.get("ts", 0) < INTERVAL:
        return False
    cards = store.study_cards(24)
    if len(cards) < 3:
        return False
    stats = observed(store, cards)
    trial_stats = store.trial_stats()
    if trial_stats:
        stats["проверки штатным исполнителем"] = trial_stats
    methods = state.get("method_learning") or {}
    if methods.get("summary"):
        stats["живые проходы по типам задач"] = methods["summary"]
    if methods.get("replay"):
        stats["синтетическое сравнение выгрузок"] = methods["replay"]
    pending_checks = store.study_link_candidates(3)
    if (not pending_checks and cards[0]["id"] == last.get("latest") and stats["применения"] == last.get("uses")
            and trial_stats == last.get("trial_stats", [])):
        return False
    sample = cards[:8]
    known = {card["id"] for card in sample}
    neighbor_ids = dict.fromkeys(cid for card in sample
                                 for cid in memory.lesson_neighbors(card["id"], 2)
                                 if cid not in known)
    sample += [card for cid in list(neighbor_ids)[:6] if (card := store.study_card(cid))]
    known = {card["id"] for card in sample}
    check_ids = dict.fromkeys(pair[key] for pair in pending_checks for key in ("first_id", "second_id")
                             if pair[key] not in known)
    sample += [card for cid in check_ids if (card := store.study_card(cid))]
    data = [{k: c.get(k) for k in ("id", "question", "confidence", "source", "source_date",
                                   "superseded_by", "knowledge_status", *CHECK_FIELDS)} for c in sample]
    candidates = [{"first": p["first_id"], "second": p["second_id"], "kind": p["kind"],
                   "hypothesis": p["note"]} for p in pending_checks]
    answer = await study._ask(state, PROMPT, {"cards": data, "observed": stats,
                                            "check_candidates": candidates}, SCHEMA,
                              action="самообучение · оценивает методы и связи", phase="maintenance")
    if answer is None:
        return True
    links = relations(answer["relations"], sample)
    checks = link_checks(pending_checks, answer["checks"], data)
    tested = []
    allowed = {card["id"] for card in sample}
    for probe in answer["probes"][:3]:
        if not isinstance(probe, dict):
            continue
        query, expected = _line(probe.get("query"), 220), _line(probe.get("expected"), 40)
        if not query or expected not in allowed or not memory.vectors:
            continue
        key = "lesson:" + expected
        if key not in memory.vectors:
            continue
        lexical = await memory.search(query, {"lesson"}, 3, semantic=False)
        hybrid = await memory.search(query, {"lesson"}, 3)
        tested.append({"query": query, "expected": expected,
                       "lexical": key in {e.id for e in lexical},
                       "hybrid": key in {e.id for e in hybrid}})
    text = _line(answer.get("analysis"), 1100) or "Оценка накопленных выводов."
    for key, row in stats["поиски"].items():
        if row["исследований"]:
            text += (f"\n{key.capitalize()} — {row['дали приём']} применимых из "
                     f"{row['исследований']}, источников {row['проверенных источников']}.")
    if tested:
        text += (f"\nПроверка поиска по памяти в первых трёх ответах — слова "
                 f"{sum(t['lexical'] for t in tested)}/{len(tested)}, "
                 f"смысл и слова {sum(t['hybrid'] for t in tested)}/{len(tested)}.")
    report = {"ts": now, "text": text, "observed": stats, "probes": tested,
              "next_question": _line(answer.get("next_question"), 240)}
    store.finish_study_maintenance(links, report, {"ts": now, "latest": cards[0]["id"],
                                                   "uses": stats["применения"], "trial_stats": trial_stats}, checks)
    memory.dirty()
    study._save(state, f"консолидация и оценка методов — связей {len(links)}, проверок {len(checks)}")
    return True
