"""Reproducible measurements and manual change proposals."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import resource
import statistics
import time
from collections import Counter
from dataclasses import asdict, replace

from .. import recall
from .dataset import corpus
from .repository import EXPERIMENT_PROTOCOL
from .retrieval import Retriever
from .search import Lexicon, Policy, dense_rank, normalize

PRESETS = {
    "A": ("fast", False, False, False),
    "B": ("fast", False, False, False),
    "C": ("precise", False, True, False),
    "D": ("deep", True, False, False),
    "E": ("deep", True, True, False),
    "F": ("deep", True, True, True),
    "G": ("auto", True, True, True),
}


def legacy(query: str, records, scores: dict) -> list[str]:
    stems = recall.stems(query.replace("-", " "))
    order = []
    for key, record in records.items():
        if record.status == "archived":
            continue
        body = normalize(record.passage())
        hits = sum(stem in body for stem in stems)
        match = scores.get(key, 0)
        if (hits >= min(2, len(stems)) and hits) or match >= .84:
            old_score = max(0, match - .70) * 3 + hits / max(1, len(stems)) * .42
            order.append((key, old_score))
    return [key for key, _ in sorted(order, key=lambda row: (-row[1], row[0]))[:5]]


def percentile(values: list[float], percent: float) -> float | None:
    if not values:
        return None
    return round(sorted(values)[max(0, math.ceil(percent * len(values)) - 1)], 3)


def quality(case, ids: list[str], limit=5) -> dict:
    ids = ids[:limit]
    gold = set(case.gold)
    alternatives = set(case.duplicates)
    if alternatives and gold:
        anchor = sorted(alternatives)[0]
        gold = (gold - alternatives) | {anchor}
        ids_for_score = [anchor if key in alternatives else key for key in ids]
    else:
        ids_for_score = ids
    gain = []
    seen = set()
    for key in ids_for_score:
        gain.append(int(key in gold and key not in seen))
        seen.add(key)
    ideal = sum(1 / math.log2(i + 2) for i in range(min(len(gold), limit)))
    first = next((i for i, value in enumerate(gain, 1) if value), 0)
    return {"recall": sum(gain) / len(gold) if gold else None,
            "precision": sum(gain) / max(1, len(ids)) if gold else None,
            "mrr": 1 / first if first else 0.0,
            "ndcg": sum(value / math.log2(i + 2) for i, value in enumerate(gain)) / ideal if ideal else None,
            "missed": bool(gold and not first), "false_when_absent": bool(not gold and ids),
            "absent": not gold, "wrong_scope": len(set(ids) & set(case.wrong)),
            "duplicates": max(0, len(set(ids) & alternatives) - 1)}


def combine(rows: list[dict]) -> dict:
    values = {}
    for key in ("recall", "precision", "mrr", "ndcg"):
        data = [row[key] for row in rows if row[key] is not None and not row["absent"]]
        values[key + "_at_5"] = round(statistics.mean(data), 4) if data else None
    elapsed = [row["ms"] for row in rows]
    absent = sum(row["absent"] for row in rows)
    return {**values, "queries": len(rows), "absent_queries": absent,
            "missed": sum(row["missed"] for row in rows),
            "false_when_absent": sum(row["false_when_absent"] for row in rows),
            "wrong_scope": sum(row["wrong_scope"] for row in rows), "duplicates": sum(row["duplicates"] for row in rows),
            "p50_ms": percentile(elapsed, .50), "p95_ms": percentile(elapsed, .95),
            "mean_context_bytes_bound": round(statistics.mean(row["bytes"] for row in rows), 2) if rows else 0,
            "routes": dict(Counter(row["route"] for row in rows)),
            "fallbacks": sum(row["fallback"] for row in rows),
            "qwen_added": sum(row["qwen_added"] for row in rows),
            "graph_added": sum(row["graph_added"] for row in rows),
            "rerank_changed": sum(row["rank_changed"] for row in rows)}


async def evaluate(records, cases, edges, *, variants=("A", "B", "C", "D", "E", "F", "G"),
                   policy=None, e5=None, deep=None, ranker=None, purpose="recall") -> dict:
    policy = policy or Policy()
    lexicon = Lexicon(records)
    engine = Retriever(policy)
    report = {}
    kinds = {record.kind for record in records.values()}
    for variant in variants:
        requested, qwen, rerank, graph = PRESETS[variant]
        missing = [name for name, enabled, provider in
                   (("qwen4b", qwen, deep), ("reranker", rerank, ranker)) if enabled and provider is None]
        if missing:
            report[variant] = {"status": "requires_local_model", "missing": missing}
            continue
        rows = []
        for case in cases:
            started = time.perf_counter()
            if variant == "A":
                base_scores = await e5(case.query, set(records)) if e5 else {}
                ids = legacy(case.query, records, base_scores)
                actual = "legacy"
                context_bytes = sum(min(500, len(records[key].text.encode())) for key in ids)
                measure = {}
            else:
                result = await engine.run(case.query, records, lexicon, kinds=kinds, purpose=purpose,
                                          requested=requested, light=e5, deep=deep if qwen else None,
                                          rerank=ranker if rerank else None,
                                          edges=edges if graph or variant == "G" else [])
                ids = [item["id"] for item in result.selection.items]
                actual = result.actual
                context_bytes = result.selection.bytes
                measure = result.metrics
            rows.append({**quality(case, ids), "category": case.category, "ms": 1000 * (time.perf_counter() - started),
                         "route": actual, "bytes": context_bytes, "fallback": measure.get("fallbacks", 0),
                         "qwen_added": measure.get("qwen_added", 0), "graph_added": measure.get("graph_added", 0),
                         "rank_changed": measure.get("rank_changed", False)})
        report[variant] = {"status": "measured", **combine(rows),
                           "categories": {category: combine([r for r in rows if r["category"] == category])
                                          for category in sorted({r["category"] for r in rows})}}
    return report


def report(repo) -> dict:
    data = repo.statistics()
    ms = [row.get("ms", 0) for row in data]
    proposals = repo.proposals()
    return {"runs": len(data), "routes": dict(Counter(row.get("actual") for row in data)),
            "fallbacks": sum(row.get("fallbacks", 0) for row in data),
            "qwen_added": sum(row.get("qwen_added", 0) for row in data),
            "graph_added": sum(row.get("graph_added", 0) for row in data),
            "rerank_changed": sum(row.get("rank_changed", False) for row in data),
            "selected_channels": dict(sum((Counter(row.get("selected_channels", {})) for row in data), Counter())),
            "selected_lessons": sum(row.get("selected_kinds", {}).get("lesson", 0) for row in data),
            "rejected": dict(sum((Counter(row.get("rejected", {})) for row in data), Counter())),
            "latency_p50_ms": percentile(ms, .5), "latency_p95_ms": percentile(ms, .95),
            "proposals": proposals, "lesson_outcomes": repo.lesson_outcomes()}


CHECK_METRICS = ("recall_at_5", "precision_at_5", "ndcg_at_5", "false_when_absent", "wrong_scope", "duplicates")


def improve(base: dict, other: dict) -> bool:
    higher = CHECK_METRICS[:3]
    lower = CHECK_METRICS[3:]
    return (all(other[key] >= base[key] for key in higher)
            and all(other[key] <= base[key] for key in lower)
            and any(other[key] != base[key] for key in CHECK_METRICS))


def proposal_cases(cases) -> tuple[list, list]:
    design, validation = [], []
    tune = [case for case in cases if case.split == "tune"]
    parents = {}

    def root(record_id):
        while record_id in parents:
            record_id = parents[record_id]
        return record_id

    for case in tune:
        roots = sorted({root(cid) for cid in (*case.gold, *case.wrong, *case.duplicates)})
        for cid in roots[1:]:
            parents[cid] = roots[0]
    for case in tune:
        involved = (*case.gold, *case.wrong, *case.duplicates)
        group = root(involved[0]) if involved else case.query
        (validation if hashlib.sha256(group.encode()).digest()[0] % 3 == 0 else design).append(case)
    return design, validation


async def policy_trial(policy: Policy, alternatives: list[Policy]) -> dict | None:
    records, cases, edges = corpus()
    design, validation = proposal_cases(cases)
    if min(len(design), len(validation)) < 10 or not all(
            any(row.gold for row in part) and any(not row.gold for row in part) for part in (design, validation)):
        return None

    async def run(rows, settings):
        return (await evaluate(records, rows, edges, variants=("B",), policy=settings))["B"]

    base = await run(design, policy)
    best, settings = base, None
    for alternative in alternatives:
        other = await run(design, alternative)
        if improve(best, other):
            best, settings = other, alternative
    if settings is None:
        return None
    first = await run(validation, policy)
    second = await run(validation, settings)
    if not improve(first, second):
        return None
    return {"protocol": EXPERIMENT_PROTOCOL, "dataset": "synthetic-v1:tune grouped split",
            "channel": "lexical_only", "base": asdict(policy), "proposal": asdict(settings),
            "development_queries": len(design), "validation_queries": len(validation),
            "comparison": {key: [first[key], second[key]] for key in (*CHECK_METRICS, "p95_ms")}}


def maintenance_proposal(repo, policy: Policy) -> None:
    last = repo.store.get("mem2_experiment_at", 0)
    if time.time() - last < 86400:
        return
    logs = repo.statistics()
    logs = [row for row in logs if "context_count" in row and row.get("purpose") == "recall"]
    if len(logs) < 25:
        return
    alternatives = []
    if policy.candidates < 60 and any(not row["context_count"] or row.get("rejected", {}).get("candidate_budget")
                                      for row in logs):
        alternatives.append(replace(policy, candidates=min(60, policy.candidates + 6)))
    if policy.rrf_k > 3 and any(len(row.get("selected_channels", {})) > 1 for row in logs):
        alternatives.append(replace(policy, rrf_k=max(3, policy.rrf_k - 4)))
    if policy.duplicate_limit > .65 and any(row.get("rejected", {}).get("duplicate") for row in logs):
        alternatives.append(replace(policy, duplicate_limit=max(.65, round(policy.duplicate_limit - .04, 2))))
    repo.store.set("mem2_experiment_at", time.time())
    if not alternatives:
        return
    manifest = asyncio.run(policy_trial(policy, alternatives))
    if manifest:
        identity = {key: manifest[key] for key in ("protocol", "dataset", "base", "proposal")}
        key = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()[:16]
        repo.propose(key, manifest)


async def encode_corpus(encode, records, batch=8):
    items = list(records.values())
    result = {}
    for start in range(0, len(items), batch):
        chunk = items[start:start + batch]
        encoded = await encode([record.passage()[:1700] for record in chunk], query=False)
        if len(encoded) != len(chunk):
            raise RuntimeError("model did not return a full batch")
        result.update((record.id, vector) for record, vector in zip(chunk, encoded))
    return result


def dense_provider(encode, index):
    async def search(text, scope):
        query = await encode([text], query=True)
        return dense_rank(query[0], index, scope) if query else {}
    return search


def cpu_metrics():
    usage = resource.getrusage(resource.RUSAGE_SELF)
    children = resource.getrusage(resource.RUSAGE_CHILDREN)
    return {"process_peak_rss_kib": usage.ru_maxrss, "finished_children_peak_rss_kib": children.ru_maxrss,
            "cpu_total_s": round(usage.ru_utime + usage.ru_stime + children.ru_utime + children.ru_stime, 3)}
