"""Retrieval, rank fusion and admission use separate evidence and budgets."""

from __future__ import annotations

import math
import re
import statistics
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field, replace
from datetime import date
from difflib import get_close_matches

from .. import recall
from ..memory_terms import russian_stems
from .grounding import ABSENT_VALUE, STATEMENTS, price_subject, requested_field, supports_field

WORD = re.compile(r"\d+(?:\.\d+)+|[a-zа-яё0-9][a-zа-яё0-9]+(?:[-_][a-zа-яё0-9]+)*", re.I)
ALIASES = {
    "сидрим": "seedream", "сидрем": "seedream", "блендер": "blender", "блендэр": "blender",
    "гит": "git", "гитхаб": "github", "онникс": "onnx", "ютуб": "youtube", "ютьюб": "youtube",
    "виспер": "whisper", "вишпер": "whisper", "куэн": "qwen", "квен": "qwen",
    "сбер": "sber", "фосагро": "phor", "лукойл": "lkoh",
}
STOP = recall.STOP | set(("почему который какое какая какие было давно было сейчас расскажи найти "
                          "вспомни напомни значит изучить говорит именно просто сегодня хотела "
                          "нужно будет хочу надо стоит очень можно способы сказал ранее время "
                          "through were what about with that this where using should "
                          "могу может есть какие еще мне для через тебе себя работало "
                          "сделать покажи помню какие какое поищи знать уже нашла").split())
PRODUCTS = {"seedream", "blender", "glm", "qwen", "whisper", "python", "claude", "e5", "yt-dlp",
            "git", "github", "onnx", "youtube", "qt", "gtk", "sqlite", "cuda", "heather", "moex"}
TICKERS = {"sber", "sberp", "phor", "lkoh", "gazp", "tatn", "tatnp", "yakt", "ymk", "nvtkl", "nvtk"}
VERSION = re.compile(r"\b([\w-]+)\s*(?:v(?:er(?:sion)?)?\.?\s*|верси[яиюей]+\s*)?(\d+\.\d+(?:\.\d+)?)(?![\d.])", re.I)
ISO_DAY = re.compile(r"\b(20\d{2})-(0[1-9]|1[0-2])-([0-2]\d|3[01])\b")
RU_DAY = re.compile(r"\b([0-2]?\d|3[01])\.(0?[1-9]|1[0-2])\.(20\d{2})\b")
YEAR = re.compile(r"\b(20\d{2})\s+год\w*\b", re.I)
YEAR_QUARTER = re.compile(r"\b(20\d{2})\s*-?\s*q([1-4])\b", re.I)
QUARTER_YEAR = re.compile(
    r"\b([1-4]|iv|iii|ii|i)\s*(?:-?й\s+)?квартал\w*\s+(20\d{2})\b", re.I)
HISTORY = re.compile(r"\b(истори\w*|прошл\w*|раньше|прежн\w*|устаревш\w*|сравни\w*|стар\w*)\b", re.I)
COMPLEX = re.compile(r"\b(глубок\w*|сопостав\w*|сравни\w*|восстанов\w*|противореч\w*|объедини\w*|свяж\w*)\b", re.I)
IDENTIFIER = re.compile(r"([a-z]{2,9})\d{2,7}")
QUOTED_NAME = re.compile(r'«([^»\n]{2,64})»|"([^"\n]{2,64})"')
NAME_CASE = re.compile(r"^([а-я]{4,})(?:ами|ями|ах|ях|ом|ем|ой|ей|ов|ев|а|я|у|ю|е|ы|и)$")
PARAPHRASE_GROUPS = (
    ("объяснение", "причина"), ("промолчать", "молчание"),
    ("полномочие", "право"), ("отправить", "отослать"),
)


def paraphrase_terms() -> dict[str, frozenset[str]]:
    stems = russian_stems({word for group in PARAPHRASE_GROUPS for word in group})
    groups = [frozenset(stems[word] for word in group) for group in PARAPHRASE_GROUPS]
    return {term: group - {term} for group in groups for term in group}


PARAPHRASES = paraphrase_terms()


def normalize(text: str) -> str:
    return text.casefold().replace("ё", "е")


def words(text: str) -> list[str]:
    return [ALIASES.get(word, word) for word in WORD.findall(normalize(text))]


def term_forms(vocabulary: set[str]) -> dict[str, str]:
    stems = russian_stems(vocabulary | STOP)
    excluded = {stems[word] for word in STOP}
    return {word: stems[word] for word in vocabulary if stems[word] not in excluded}


def version_key(text: str) -> str:
    parts = [str(int(part)) for part in text.split(".")]
    if len(parts) == 3 and parts[-1] == "0":
        parts.pop()
    return ".".join(parts)


@dataclass
class Facets:
    entities: frozenset[str] = frozenset()
    versions: frozenset[tuple[str, str]] = frozenset()
    dates: frozenset[str] = frozenset()
    periods: frozenset[str] = frozenset()


def calendar_day(year: str, month: str, day: str) -> str | None:
    try:
        return date(int(year), int(month), int(day)).isoformat()
    except ValueError:
        return None


def facets(text: str) -> Facets:
    text = normalize(text)
    tokens = words(text)
    versions = set()
    for product, version in VERSION.findall(text):
        product = ALIASES.get(product, product)
        if product in PRODUCTS:
            versions.add((product, version_key(version)))
    dates = {calendar_day(*parts) for parts in ISO_DAY.findall(text)}
    dates.update(calendar_day(year, month, day) for day, month, year in RU_DAY.findall(text))
    dates.discard(None)
    roman_quarters = {"i": "1", "ii": "2", "iii": "3", "iv": "4"}
    periods = {f"{year}Q{quarter}" for year, quarter in YEAR_QUARTER.findall(text)}
    periods.update(f"{year}Q{roman_quarters.get(quarter, quarter)}"
                   for quarter, year in QUARTER_YEAR.findall(text))
    explicit_years = {period[:4] for period in periods}
    periods.update(set(YEAR.findall(text)) - explicit_years)
    entities = (set(tokens) & (PRODUCTS | TICKERS)) | {p for p, _ in versions}
    entities.update(token for token in tokens if IDENTIFIER.fullmatch(token))
    entities.update(ALIASES.get(x, x) for x in re.findall(r"\bтикер\s+([a-z][a-z0-9]{1,8})\b", text))
    return Facets(frozenset(entities), frozenset(versions), frozenset(dates), frozenset(periods))


@dataclass
class Record:
    id: str
    kind: str
    title: str
    text: str
    source: str
    received: float = 0
    status: str = "unknown"
    confidence: str = ""
    replaces: str = ""
    attributes: Facets = field(default_factory=Facets)
    compatible: frozenset[tuple[str, str]] = frozenset()
    origin_type: str = "note"
    provenance: str = ""
    source_date: str = ""
    source_evidence: str = ""

    def passage(self) -> str:
        return self.title + "\n" + self.text


@dataclass
class Query:
    text: str
    scope: Facets
    historical: bool
    complex: bool
    field: str = ""
    exact_facts: bool = False
    name: str = ""
    price_terms: frozenset[str] = frozenset()

    @classmethod
    def parse(cls, text: str, *, quantities=False, exact_facts=False) -> Query:
        text = " ".join(text.split())[:900]
        field = requested_field(text, quantities=quantities, details=exact_facts)
        names = [" ".join(words(left or right)) for left, right in QUOTED_NAME.findall(text)] if exact_facts else []
        target = set(words(price_subject(text))) if exact_facts and field == "price" else set()
        return cls(text, facets(text), bool(HISTORY.search(text)), bool(COMPLEX.search(text)),
                   field, exact_facts, names[0] if len(names) == 1 else "",
                   frozenset(term_forms(target).values()) if target else frozenset())


def applicability(query: Query, record: Record) -> tuple[str, str]:
    if record.status == "archived" and not query.historical:
        return "excluded", "archived"
    wanted_tickers = query.scope.entities & TICKERS
    actual_tickers = record.attributes.entities & TICKERS
    if wanted_tickers and actual_tickers and wanted_tickers.isdisjoint(actual_tickers):
        return "mismatch", "ticker"
    for wanted in query.scope.entities:
        ident = IDENTIFIER.fullmatch(wanted)
        if ident and wanted not in record.attributes.entities:
            related = (IDENTIFIER.fullmatch(term) for term in record.attributes.entities)
            if any(match and match[1] == ident[1] for match in related):
                return "mismatch", "identifier"
    exact = set(record.attributes.versions) | set(record.compatible)
    unknown = False
    scoped = False
    for product in {name for name, _ in query.scope.versions}:
        wanted = {v for name, v in query.scope.versions if name == product}
        actual = {v for name, v in exact if name == product}
        if actual and wanted.isdisjoint(actual):
            return "mismatch", "version"
        unknown |= not actual
        scoped = True
    if query.scope.dates:
        scoped = True
        if record.attributes.dates and query.scope.dates.isdisjoint(record.attributes.dates):
            return "mismatch", "date"
        unknown |= not record.attributes.dates
    if query.scope.periods:
        scoped = True
        actual_dates = record.attributes.dates
        actual_periods = record.attributes.periods
        if actual_dates or actual_periods:
            all_periods = actual_periods | {f"{day[:4]}Q{(int(day[5:7]) - 1) // 3 + 1}" for day in actual_dates}
            matched = any(p in all_periods or (len(p) == 4 and any(v.startswith(p) for v in all_periods))
                          for p in query.scope.periods)
            if not matched:
                if any(len(p) > 4 and p[:4] in all_periods for p in query.scope.periods):
                    unknown = True
                else:
                    return "mismatch", "period"
        else:
            unknown = True
    if query.scope.entities:
        scoped = True
        unknown |= not query.scope.entities.issubset(record.attributes.entities)
    return ("match", "") if scoped and not unknown else ("unknown", "")


@dataclass
class Policy:
    candidates: int = 24
    rerank_count: int = 16
    graph_count: int = 4
    rrf_k: int = 24
    semantic_lift: float = 2.7
    rerank_min: float = .65
    context_budget: int = 1400
    deep_budget: int = 2600
    duplicate_limit: float = .86
    grounding: bool = True
    chat_coverage: float = .35
    recall_coverage: float = .35


PROFILE_KNOBS = {
    "candidates": (int, 10, 60),
    "rrf_k": (int, 3, 100),
    "duplicate_limit": (float, .65, .98),
}


def tuned_policy(base: Policy, values) -> Policy | None:
    configured = asdict(base)
    if not isinstance(values, dict) or values.keys() != configured.keys():
        return None
    changes = {key: value for key, value in values.items() if value != configured[key]}
    for key, value in changes.items():
        if key not in PROFILE_KNOBS:
            return None
        kind, low, high = PROFILE_KNOBS[key]
        if type(value) is not kind or not low <= value <= high:
            return None
    if type(values["candidates"]) is not int or values["candidates"] < base.rerank_count:
        return None
    return replace(base, **changes)


class Lexicon:
    def __init__(self, records: dict[str, Record]):
        tokenized = {key: words(record.passage()) for key, record in records.items()}
        self.normalized = term_forms({term for tokens in tokenized.values() for term in tokens})
        self.postings = defaultdict(list)
        self.by_record = {}
        for key, tokens in tokenized.items():
            counts = Counter(self.normalized[t] for t in tokens if t in self.normalized)
            self.by_record[key] = counts
            for term, count in counts.items():
                self.postings[term].append((key, count))
        self.lengths = {key: sum(counts.values()) for key, counts in self.by_record.items()}
        self.average = max(1, sum(self.lengths.values()) / max(1, len(records)))

    def rank(self, query: Query, scope: set[str], *, paraphrases=False) -> tuple[list[str], dict[str, set], int]:
        original = list(dict.fromkeys(words(query.text)))[:48]
        normalized = term_forms(set(original))
        terms = set(normalized.values())
        possible = []
        for original_word in original:
            term = normalized.get(original_word, "")
            if term and len(term) >= 6 and term not in self.postings:
                possible.extend(get_close_matches(term, self.postings, n=1, cutoff=.86))
        scores = defaultdict(float)
        evidence = defaultdict(set)
        n = max(1, len(self.lengths))
        for term in terms | set(possible[:2]):
            variants = {term: 1.0}
            if paraphrases:
                variants.update((other, .5) for other in PARAPHRASES.get(term, ()) if other not in terms)
            best = {}
            for variant, weight in variants.items():
                posting = self.postings.get(variant, ())
                idf = math.log1p((n - len(posting) + .5) / (len(posting) + .5))
                for key, count in posting:
                    if key in scope:
                        length_weight = .25 + .75 * self.lengths[key] / self.average
                        score = weight * idf * (2.2 * count / (count + 1.2 * length_weight))
                        best[key] = max(best.get(key, 0), score)
            for key, score in best.items():
                scores[key] += score
                if term in self.by_record[key] or not paraphrases:
                    evidence[key].add(term)
        return sorted(scores, key=lambda key: (-scores[key], key)), evidence, len(terms)


def dense_rank(query_vector, vectors: dict, scope: set[str]) -> dict[str, float]:
    if query_vector is None:
        return {}
    scores = {}
    for key in scope & vectors.keys():
        vector = vectors[key]
        if len(vector) == len(query_vector):
            score = sum(a * b for a, b in zip(vector, query_vector))
            if math.isfinite(score):
                scores[key] = score
    return dict(sorted(scores.items(), key=lambda item: (-item[1], item[0])))


def standout(scores: dict[str, float], lift: float, *, corroborated=False) -> set[str]:
    """Treat a result as semantic evidence only if it stands out in this distribution."""
    if len(scores) < 5:
        return set()
    vals = list(scores.values())
    median = statistics.median(vals)
    spread = statistics.median(abs(v - median) for v in vals)
    # The minimum difference is against this query's distribution, not a global cosine cut.
    scale = max(.007, spread)
    if not corroborated and vals[0] - vals[1] < max(.005, .8 * scale):
        return set()
    return {key for key, score in list(scores.items())[:3]
            if score - median >= lift * scale and (corroborated or vals[0] - score <= scale)}


def fuse(rankings: dict[str, list[str]], k: int) -> tuple[list[str], dict[str, dict[str, int]]]:
    positions = defaultdict(dict)
    for channel, ranking in rankings.items():
        for rank, key in enumerate(dict.fromkeys(ranking), 1):
            positions[key][channel] = rank
    scores = {key: sum(1.0 / (k + rank) for rank in ranks.values()) for key, ranks in positions.items()}
    return sorted(scores, key=lambda key: (-scores[key], min(positions[key].values()), key)), positions


def entity_rank(query: Query, records: dict[str, Record], scope: set[str]) -> list[str]:
    matches = []
    for key in scope:
        record = records[key]
        entities = query.scope.entities & record.attributes.entities
        versions = query.scope.versions & (record.attributes.versions | record.compatible)
        dates = query.scope.dates & record.attributes.dates
        if versions or entities or dates:
            matches.append((key, len(versions), len(dates), len(entities), record.status == "verified"))
    return [key for key, *_ in sorted(matches, key=lambda item: tuple(-c for c in item[1:]) + (item[0],))]


def token_bound(value: str) -> int:
    # UTF-8 bytes are a conservative bound for an unknown reply-model tokenizer.
    return len(value.encode("utf-8"))


def context_item(record: Record, status: str) -> dict:
    item = {"id": record.id, "type": record.origin_type, "source": record.source[:230],
            "received": record.received, "status": record.status, "confidence": record.confidence,
            "replacement": record.replaces, "applicability": status, "title": record.title[:160],
            "text": record.text[:650]}
    if record.source_date:
        item["source_date"] = record.source_date
    return item


@dataclass
class Selection:
    items: list[dict]
    dropped: dict[str, str]
    bytes: int


def field_in_context(field: str, title: str, text: str) -> bool:
    return supports_field(field, text if field == "calendar" else f"{title}\n{text}")


def named_subject_present(name: str, text: str) -> bool:
    tokens = words(text)
    if f" {name} " in f" {' '.join(tokens)} ":
        return True
    wanted = name.split()
    stems = russian_stems(set(tokens + wanted))
    # A quoted owner-supplied name may be declined in the query but written in the nominative in the note.
    query_forms = []
    for term in wanted:
        declined = NAME_CASE.match(term)
        query_forms.append({term, stems[term]} | ({declined[1]} if declined else set()))
    return any(all(term in forms or stems[term] in forms
                   for term, forms in zip(tokens[start:start+len(wanted)], query_forms))
               for start in range(len(tokens) - len(wanted) + 1))


def value_in_context(query: Query, title: str, text: str) -> bool:
    if not query.exact_facts:
        return field_in_context(query.field, title, text)
    visible = f"{title}\n{text}"
    if query.name and (query.field or query.scope.dates) and not named_subject_present(query.name, visible):
        return False
    if query.price_terms:
        for statement in STATEMENTS.split(visible):
            if supports_field("price", statement) and not ABSENT_VALUE.search(statement):
                terms = term_forms(set(words(statement)))
                if query.price_terms.issubset(terms.values()):
                    return True
        return False
    return supports_field(query.field, text if query.field == "calendar" else visible, details=True)


def admission(query: Query, record: Record, matches: set, term_count: int, evidence: bool, *,
              policy: Policy | None = None, purpose: str = "recall") -> tuple[str, str]:
    compatible, reason = applicability(query, record)
    if reason:
        return compatible, reason
    if record.status == "inactive" and not query.historical:
        return compatible, "inactive"
    if query.scope.versions and compatible == "unknown" and not query.historical:
        return compatible, "version_not_established"
    if query.exact_facts and query.scope.dates and query.scope.dates.isdisjoint(record.attributes.dates):
        return compatible, "date_not_established"
    keyword = len(matches) >= (1 if term_count == 1 else 2)
    precise = query.scope.versions or query.scope.periods or query.scope.dates
    scoped = compatible == "match" and (term_count <= 2 or bool(matches) and precise)
    if policy and policy.grounding:
        if (query.field and not (matches or scoped)) or not value_in_context(
                query, record.title[:160], record.text[:650]):
            return compatible, "missing_requested_field"
        coverage = policy.chat_coverage if purpose == "chat" else policy.recall_coverage
        if query.field == "clock":
            coverage = min(coverage, 1 / 3)
        keyword &= len(matches) >= coverage * term_count
    return compatible, "" if keyword or scoped or evidence else "insufficient_evidence"


def select(query: Query, ordered: list[str], records: dict[str, Record], lexicon: Lexicon,
           lexical: dict[str, set], term_count: int, semantic: set[str], reranked: dict[str, float],
           graph_evidence: set[str], policy: Policy, *, purpose: str, limit: int,
           prioritize_field=False) -> Selection:
    import json

    budget = policy.context_budget if purpose == "chat" else policy.deep_budget
    chosen = []
    dropped = {}
    sizes = Counter()
    selected_text = set()
    selected_tokens = []
    used = 2
    if policy.grounding and query.field and prioritize_field:
        ordered = sorted(ordered, key=lambda key: (
            applicability(query, records[key])[0] != "match",
            not value_in_context(query, records[key].title[:160], ""),
        ))
    for key in ordered:
        record = records[key]
        backed = key in semantic or key in graph_evidence or reranked.get(key, 0) >= policy.rerank_min
        compatible, why = admission(query, record, lexical.get(key, set()), term_count, backed,
                                    policy=policy, purpose=purpose)
        if why:
            dropped[key] = why
            continue
        if purpose == "chat" and (sizes["lesson"] >= 2 if record.kind == "lesson" else sizes["note"] >= 3):
            dropped[key] = "kind_limit"
            continue
        text = normalize(" ".join(record.text.split()))
        tokens = set(lexicon.by_record.get(key, ()))
        # The word index omits short particles. Do not merge opposite claims or
        # let an assistant's near-duplicate displace the owner's own statement.
        stance = (record.origin_type, bool(re.search(r"\b(?:не|нет|без|никогда)\b", text)))
        overlap = any(stance == source and len(tokens & other) / max(1, len(tokens | other)) >= policy.duplicate_limit
                      for source, other in selected_tokens)
        if (stance, text) in selected_text or (len(tokens) >= 5 and overlap):
            dropped[key] = "duplicate"
            continue
        item = context_item(record, compatible)
        cost = token_bound(json.dumps(item, ensure_ascii=False)) + 2
        if cost + used > budget:
            fixed = cost - token_bound(item["text"])
            allowance = budget - used - fixed
            item["text"] = item["text"].encode()[:max(0, allowance)].decode("utf-8", "ignore")
            cost = token_bound(json.dumps(item, ensure_ascii=False)) + 2
            if allowance < 100 or cost + used > budget:
                dropped[key] = "budget"
                continue
        if policy.grounding and not value_in_context(query, item["title"], item["text"]):
            dropped[key] = "field_outside_context"
            continue
        if len(chosen) >= limit:
            dropped[key] = "limit"
            continue
        chosen.append(item)
        used += cost
        sizes["lesson" if record.kind == "lesson" else "note"] += 1
        selected_text.add((stance, text))
        selected_tokens.append((stance, tokens))
    return Selection(chosen, dropped, used if chosen else 0)
