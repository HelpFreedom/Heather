"""One verified graph neighbour for a distinct part of an explicit recall question."""

from __future__ import annotations

import re
from dataclasses import dataclass

from .repository import digest
from .search import (
    PARAPHRASES, Policy, Query, Record, Selection, admission, applicability,
    named_subject_present, term_forms, value_in_context, words,
)


QUESTION = (r"\b(?:(?:(?:в|по|на)\s+)?как\w*|что|почему|зачем|где|куда|когда|сколько|"
            r"можно\s+ли|напомни\w*|опиши\w*)\b")
BOUNDARY = re.compile(rf"(?:[?;]\s+|\s*,?\s+(?:и|а)\s+)(?={QUESTION})", re.I)
QUESTION_START = re.compile(QUESTION, re.I)
REASON_QUESTION = re.compile(r"\b(?:почему|по\s+какой\s+причине)\b", re.I)
REASON_DETAIL = re.compile(r"\b(?:причин\w*|объяснен\w*|потому\s+что|из-за)\b", re.I)
STATEMENT = re.compile(r"\n+|[.!?]\s+")
SCAFFOLD = {"потом", "понять", "итоге", "далее", "затем", "тогда", "туда", "можно", "назови", "укажи"}
KINDS = {"extends", "requires"}


def query_terms(text: str) -> set[str]:
    return {stem for stem in term_forms(set(words(text)) - SCAFFOLD).values() if len(stem) > 2}


def match(asked: set[str], text: str, *, reason=False) -> set[str]:
    phrases = (phrase for phrase in STATEMENT.split(text) if REASON_DETAIL.search(phrase)) if reason else (text,)
    stated = set().union(*(query_terms(phrase) for phrase in phrases))
    return {term for term in asked if term in stated or PARAPHRASES.get(term, frozenset()) & stated}


@dataclass(frozen=True)
class Focus:
    seed: str
    neighbour: str
    detail: Query
    missing: set[str]
    reason: bool

    def covered(self, title: str, text: str) -> set[str]:
        if self.detail.name and not named_subject_present(self.detail.name, title + "\n" + text):
            return set()
        if not value_in_context(self.detail, title, text):
            return set()
        return match(self.missing, text, reason=self.reason)

    def kept(self, original: Selection, enriched: Selection) -> bool:
        existing = next(item for item in original.items if item["id"] == self.seed)
        visible = {item["id"]: item for item in enriched.items}
        seed, other = visible.get(self.seed), visible.get(self.neighbour)
        return bool(seed and other and seed["text"].startswith(existing["text"])
                    and self.covered(other["title"], other["text"]))


def find_focus(query: Query, selection: Selection, records: dict[str, Record], edges, scope: set[str],
               policy: Policy, *, purpose: str, evidence: dict, term_count: int, quantities=False) -> Focus | None:
    parts = BOUNDARY.split(query.text, maxsplit=2)
    if len(parts) != 2 or not QUESTION_START.search(parts[0]):
        return None
    first = query_terms(parts[0])
    detail = Query.parse(parts[1], quantities=quantities, exact_facts=query.exact_facts)
    missing = query_terms(parts[1]) - first
    reason = bool(REASON_QUESTION.search(detail.text))
    if not first or not missing or not selection.items:
        return None

    for item in selection.items:
        if value_in_context(detail, item["title"], item["text"]):
            missing -= match(missing, item["text"], reason=reason)
    if not missing:
        return None

    positions = {item["id"]: index for index, item in enumerate(selection.items)}
    seeds = {item["id"] for item in selection.items
             if len(match(first, item["title"] + "\n" + item["text"])) >= 2}
    facets = detail.scope
    specific = bool(facets.entities or facets.versions or facets.dates or facets.periods)
    matches = []
    for edge in edges:
        left, right = edge["source_id"], edge["target_id"]
        if (left not in seeds or right not in scope or left == right or right in positions
                or edge["status"] != "verified" or edge["kind"] not in KINDS):
            continue
        seed, target = records[left], records[right]
        if edge.get("source_digest") != digest(seed) or edge.get("target_digest") != digest(target):
            continue
        if specific and applicability(detail, target)[0] != "match":
            continue
        if admission(query, target, evidence.get(right, set()), term_count, True,
                     policy=policy, purpose=purpose)[1]:
            continue
        focus = Focus(left, right, detail, missing, reason)
        covered = focus.covered(target.title[:160], target.text[:650])
        if covered and not admission(detail, target, covered, len(missing), True, policy=policy, purpose=purpose)[1]:
            matches.append((-len(covered), positions[left], right, focus))
    return min(matches, key=lambda item: item[:3])[-1] if matches else None
