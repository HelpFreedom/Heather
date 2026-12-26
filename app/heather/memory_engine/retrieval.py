"""Bounded, inspectable routing. An embedding channel can nominate any record."""

from __future__ import annotations

import re
import time
from collections import Counter
from dataclasses import dataclass, field

from .graph_focus import find_focus
from .models import ModelUnavailable
from .search import (
    Lexicon, Policy, Query, Record, Selection, admission, applicability, entity_rank, fuse, select, standout,
    term_forms, words,
)

MODES = {"auto", "fast", "precise", "deep", "background"}
EXPLICIT = re.compile(r"\b(вспомни\w*|помнишь|напомни\w*|найди\w*|поиск\w*)\b", re.I)
MEMORY_REFERENCE = re.compile(
    r"\b(?:вспомни\w*|помнишь|напомни\w*|из памяти|записал\w*|записывал\w*|remember|recall)\b"
    r"|\b(?:мы|я|ты)\s+(?:тогда\s+)?(?:решил\w*|решал\w*|проверял\w*|проверил\w*|выбрал\w*|договорил\w*)\b"
    r"|\b(?:наш\w*|мо[иё]\w*|стар\w*|прежн\w*|прошл\w*|предыдущ\w*)\s+"
    r"(?:тз|заметк\w*|запис\w*|эксперимент\w*|решени\w*|валидаци\w*|отч[её]т\w*|исследован\w*)\b",
    re.I,
)
EXPANSION_TYPES = {"supports", "supersedes", "extends", "applies_to", "derived_from", "requires"}


@dataclass
class Result:
    route: str
    actual: str
    reason: str
    selection: Selection
    rankings: dict[str, dict[str, int]]
    fallback: list[str] = field(default_factory=list)
    metrics: dict = field(default_factory=dict)
    intent_hint: str = ""

    def diagnostics(self) -> dict:
        return {
            "route": self.route, "actual": self.actual, "reason": self.reason,
            "fallback": self.fallback, "metrics": self.metrics,
            "selected": [row["id"] for row in self.selection.items],
            "candidates": {key: {"channels": channels, "outcome": self.selection.dropped.get(key, "selected")}
                           for key, channels in self.rankings.items()},
        }


def route(query: Query, requested: str, purpose: str, first: Selection,
          lexical: list[str], semantic: dict[str, float], *, voice: bool, background: bool,
          deep: bool, rerank: bool, auto_recall=False) -> tuple[str, str]:
    if requested in ("fast", "precise", "deep", "background"):
        if voice and requested != "fast":
            return "fast", "voice_priority"
        return requested, "explicit_depth"
    if voice:
        return "fast", "voice_priority"
    if background:
        return "background", "background_request"
    incomplete = not first.items or (query.complex and len(first.items) < 2)
    if auto_recall:
        if not MEMORY_REFERENCE.search(query.text):
            return "fast", "no_memory_reference"
        if incomplete and deep:
            return "deep", "recall_auto_insufficient"
        return "fast", "insufficient_evidence" if incomplete else "sufficient_fast_evidence"
    if incomplete:
        if deep and (purpose == "recall" or query.complex or EXPLICIT.search(query.text)):
            return "deep", "insufficient_fast_evidence"
        return "fast", "insufficient_evidence"
    ordered_dense = list(semantic)
    disagree = bool(lexical and ordered_dense and lexical[0] != ordered_dense[0]
                    and lexical[0] not in ordered_dense[:3])
    if rerank and (disagree or query.complex or (query.scope.versions and len(first.items) > 1)):
        return "precise", "ambiguous_candidates"
    return "fast", "sufficient_fast_evidence"


def expand(seed: list[str], edges: list[dict], scope: set[str], limit: int) -> list[str]:
    if limit <= 0:
        return []
    found = []
    known = set(seed)
    for key in seed:
        for edge in edges:
            if edge["kind"] not in EXPANSION_TYPES or edge["status"] != "verified":
                continue
            other = edge["target_id"] if edge["source_id"] == key else None
            if edge["kind"] == "supersedes" and edge["target_id"] == key:
                other = edge["source_id"]
            if other in scope and other not in known:
                found.append(other)
                known.add(other)
                if len(found) >= limit:
                    return found
    return found


def semantic_evidence(scores: dict[str, float], lift: float, lexical: list[str], matches: dict, *, corroborate: bool) -> set[str]:
    evidence = standout(scores, lift)
    if corroborate:
        evidence.update(key for key in set(list(scores)[:3]) & set(lexical[:5]) if len(matches.get(key, ())) >= 2)
    return evidence


def applicable_order(query: Query, order: list[str], records: dict[str, Record]) -> list[str]:
    by_match = [(key, applicability(query, records[key])[0]) for key in order]
    return [key for key, status in sorted(by_match, key=lambda row: row[1] != "match")
            if status not in ("mismatch", "excluded")]


class Retriever:
    def __init__(self, policy=None):
        self.policy = policy or Policy()

    async def run(self, text: str, records: dict[str, Record], lexicon: Lexicon, *,
                  kinds: set[str], purpose="chat", requested="auto", limit=5,
                  light=None, deep=None, rerank=None, edges=(), voice=False, mode_background=False,
                  auto_recall=False, recall_selection_v2=False, recall_exact_facts=False,
                  graph_focus_only=False) -> Result:
        started = time.perf_counter()
        query = Query.parse(text, quantities=recall_selection_v2, exact_facts=recall_exact_facts)
        policy = self.policy
        requested = requested if requested in MODES else "auto"
        scope = {key for key, record in records.items() if record.kind in kinds}
        fallback = []
        lexical, evidence, term_count = lexicon.rank(query, scope, paraphrases=recall_selection_v2)
        structured = entity_rank(query, records, scope)
        light_scores = {}
        if light and scope and query.text and term_count:
            try:
                light_scores = await light(query.text, scope)
            except (ModelUnavailable, TimeoutError) as error:
                fallback.append("e5:" + (str(error) or "timeout"))
        lists = {"words": lexical[:policy.candidates], "entities": structured[:policy.candidates],
                 "e5": list(light_scores)[:policy.candidates]}
        evidence_dense = semantic_evidence(light_scores, policy.semantic_lift, lexical, evidence,
                                           corroborate=recall_selection_v2)
        # A longer paraphrase may narrowly miss the coverage cutoff. Require both
        # channels, two literal stems and at least one third of the question.
        if (lexical and lexical[0] in lists["e5"][:3] and not query.field
                and not any(vars(query.scope).values()) and lexical[0] not in evidence_dense):
            key = lexical[0]
            coverage = policy.chat_coverage if purpose == "chat" else policy.recall_coverage
            if 2 <= len(evidence[key]) < term_count * coverage:
                exact = set(term_forms(set(words(query.text)[:48])).values()) & lexicon.by_record[key].keys()
                if (len(exact) >= 2 and 3 * len(exact) >= term_count
                        and key in standout(light_scores, policy.semantic_lift, corroborated=True)):
                    evidence_dense.add(key)
        order, positions = fuse(lists, policy.rrf_k)
        base_keys = set(order[:policy.candidates])
        first_order = applicable_order(query, order, records) if auto_recall else order
        first = select(query, first_order[:policy.candidates], records, lexicon, evidence, term_count,
                       evidence_dense, {}, set(), policy, purpose=purpose, limit=limit,
                       prioritize_field=recall_selection_v2)
        depth, reason = route(query, requested, purpose, first, lexical, light_scores, voice=voice,
                              background=mode_background, deep=deep is not None and bool(scope and term_count),
                              rerank=rerank is not None, auto_recall=auto_recall)
        if reason == "voice_priority" and requested in ("precise", "deep", "background"):
            fallback.append("voice_priority")
        if not scope or not term_count:
            return Result(depth, "fast", "empty_scope_or_query", Selection([], {}, 0), {}, fallback,
                          {"ms": round((time.perf_counter() - started) * 1000, 2), "context_count": 0})
        deep_used = False
        deep_scores = {}
        if depth in ("deep", "background"):
            if deep is None:
                fallback.append("qwen:disabled")
            else:
                try:
                    deep_scores = await deep(query.text, scope)
                    deep_used = bool(deep_scores)
                    if not deep_used:
                        fallback.append("qwen:empty_index")
                except (ModelUnavailable, TimeoutError) as error:
                    fallback.append("qwen:" + (str(error) or "timeout"))
            if deep_scores:
                lists["qwen"] = list(deep_scores)[:policy.candidates]
                evidence_dense |= semantic_evidence(deep_scores, policy.semantic_lift, lexical, evidence,
                                                    corroborate=recall_selection_v2)
                order, positions = fuse(lists, policy.rrf_k)
        graph_candidates = []
        if depth in ("deep", "background") and edges and policy.graph_count and not graph_focus_only:
            eligible_seeds = [key for key in order[:8] if not admission(
                query, records[key], evidence.get(key, set()), term_count, key in evidence_dense,
                policy=policy, purpose=purpose)[1]]
            endpoints = {item[side] for item in edges for side in ("source_id", "target_id")}
            eligible_targets = {key for key in scope & endpoints if not admission(
                query, records[key], evidence.get(key, set()), term_count, True, policy=policy, purpose=purpose)[1]}
            graph_candidates = expand(eligible_seeds[:4], edges, eligible_targets, policy.graph_count)
            if graph_candidates:
                lists["graph"] = graph_candidates
                order, positions = fuse(lists, policy.rrf_k)
        constrained = applicable_order(query, order, records)
        # Allow verified neighbours to compete while preserving the four-slot deep budget.
        graph_reserve = graph_candidates[:2]
        reserve = graph_reserve + [key for key in lists.get("qwen", [])
                                   if key in constrained][:4 - len(graph_reserve)]
        subset = list(dict.fromkeys(constrained[:policy.candidates - len(reserve)] + reserve +
                                    constrained))[:policy.candidates]
        rerank_scores = {}
        before_rerank = subset.copy()
        if depth in ("precise", "deep", "background") and subset:
            if rerank is None:
                if depth == "precise":
                    fallback.append("reranker:disabled")
            else:
                batch = subset[:policy.rerank_count]
                try:
                    scores = await rerank(query.text, [records[key].passage() for key in batch])
                    if len(scores) != len(batch):
                        raise ModelUnavailable("reranker_response")
                    rerank_scores = dict(zip(batch, scores))
                    batch.sort(key=lambda key: (applicability(query, records[key])[0] != "match",
                                                -rerank_scores[key]))
                    subset = batch + subset[len(batch):]
                except (ModelUnavailable, TimeoutError) as error:
                    fallback.append("reranker:" + (str(error) or "timeout"))
        rank_changed = before_rerank != subset
        final = select(query, subset, records, lexicon, evidence, term_count, evidence_dense,
                       rerank_scores, set(graph_candidates), policy, purpose=purpose, limit=limit,
                       prioritize_field=recall_selection_v2)
        if (graph_focus_only and requested == depth == "deep" and purpose in ("recall", "diagnose")
                and edges and policy.graph_count and limit >= 2):
            focus = find_focus(query, final, records, edges, scope, policy, purpose=purpose,
                               evidence=evidence, term_count=term_count, quantities=recall_selection_v2)
            if focus:
                proposed_order = list(dict.fromkeys([focus.seed, focus.neighbour, *subset]))[:policy.candidates]
                proposed = select(query, proposed_order, records, lexicon, evidence, term_count, evidence_dense,
                                  rerank_scores, {focus.neighbour}, policy, purpose=purpose, limit=limit,
                                  prioritize_field=recall_selection_v2)
                if focus.kept(final, proposed):
                    final, subset = proposed, proposed_order
                    graph_candidates = lists["graph"] = [focus.neighbour]
                    positions.setdefault(focus.neighbour, {})["graph"] = 1
        retained_fast = False
        if auto_recall and deep_used and first.items:
            excerpts = {row["id"]: row["text"] for row in final.items}
            retained_fast = any(row["id"] not in excerpts or not excerpts[row["id"]].startswith(row["text"])
                                for row in first.items)
            if retained_fast:
                final = first
        chosen = {row["id"] for row in final.items}
        for key in order[:policy.candidates]:
            if key not in subset and key not in chosen:
                compatible, why = applicability(query, records[key])
                final.dropped[key] = why if compatible in ("mismatch", "excluded") else "candidate_budget"
        actual = "deep" if deep_used else "precise" if rerank_scores else "fast"
        if depth == "background":
            actual = "background/" + actual
        rejected = Counter(final.dropped.values())
        metrics = {"ms": round((time.perf_counter() - started) * 1000, 2), "context_count": len(chosen),
                   "requested_field": query.field,
                   "context_byte_bound": final.bytes, "candidate_count": len(subset),
                   "channels": {channel: len(keys) for channel, keys in lists.items()},
                   "selected_channels": dict(Counter(channel for key in chosen for channel in positions[key])),
                   "selected_kinds": dict(Counter(records[key].kind for key in chosen)),
                   "rejected": dict(rejected), "qwen_added": len((chosen - base_keys) & deep_scores.keys()),
                   "graph_added": len((chosen - base_keys) & set(graph_candidates)),
                   "rank_changed": rank_changed, "fallbacks": len(fallback),
                   "fast_context_retained": retained_fast,
                   "purpose": purpose, "route": depth, "actual": actual,
                   "old_selected": sum(row["status"] in ("archived", "inactive") for row in final.items)}
        visible = {key: positions[key] for key in (*subset, *final.dropped) if key in positions}
        return Result(depth, actual, reason, final, visible, fallback, metrics)
