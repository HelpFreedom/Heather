"""Накопительная запись цели Study. Источники и факты остаются в карточках."""

from __future__ import annotations

import json
from collections.abc import Callable
from hashlib import sha256

from . import study_questions


KEY_PREFIX = "study_topic:"
WORK_FIELDS = ("market_ticker", "work_anchor", "work_goal", "work_subject", "coverage_scope")
MAX_CLAIMS = 48
MAX_GAPS = 12
MAX_RELATIONS = 16
MAX_CHECKS = 6
RELATIONS = {
    "supports": "подтверждает",
    "extends": "дополняет",
    "requires": "уточняет необходимое условие",
    "contradicts": "расходится",
}


def normalize(value: str | None) -> str:
    return " ".join((value or "").casefold().split())


def owner_direction(direction: str) -> str:
    return sha256(normalize(direction).encode()).hexdigest()


def key(direction: str | None, item: dict) -> str:
    if shared := item.get("coverage_scope"):
        return KEY_PREFIX + shared
    anchor = item.get("work_anchor")
    subject = item.get("market_ticker") or item.get("work_subject")
    if direction or anchor:
        identity = ("directed" if direction else "work", normalize(direction), anchor or "",
                    normalize(subject), normalize(item.get("work_goal")))
    elif root := item.get("root") or item.get("id"):
        identity = ("root", root)
    else:
        return ""
    return KEY_PREFIX + sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()


def new(direction: str | None, item: dict, prior: list[dict]) -> dict:
    return {
        "title": direction or item.get("work_goal") or item.get("question", ""),
        "goal": item.get("work_goal") or item.get("goal") or direction or item.get("question", ""),
        "work": {name: item[name] for name in WORK_FIELDS if item.get(name)},
        "claims": [card["id"] for card in prior if is_claim(card)][:MAX_CLAIMS],
        "relations": [], "open_gaps": [], "checks": [],
    }


def is_claim(card: dict) -> bool:
    return bool(card.get("confidence") in ("средняя", "высокая") and card.get("source")
                and card.get("scope") and card.get("evidence") and card.get("finding"))


def context(topic: dict, get_card: Callable[[str], dict | None]) -> dict:
    # Обзор дополняет текущую сводку. Полные выдержки и условия доступны в карточках.
    limits = {"finding": 360, "scope": 210, "source": 500, "source_date": 10, "evidence": 220}
    recent = topic["claims"][:3]
    linked = [endpoint for item in topic["relations"] if item["from"] in recent or item["to"] in recent
              for endpoint in (item["from"], item["to"])]
    ordered = dict.fromkeys(recent + linked[:2] + topic["claims"][-1:] + topic["claims"])
    claims = []
    for card_id in ordered:
        if (card := get_card(card_id)) and is_claim(card):
            fields = ("id", "source_cached", "source_fetched_at", "finished", "superseded_by")
            claim = {name: card[name] for name in fields if card.get(name)}
            claim.update({name: card[name][:limit] for name, limit in limits.items() if card.get(name)})
            claims.append(claim)
        if len(claims) >= 6:
            break
    visible = {claim["id"] for claim in claims}
    return {
        "title": topic["title"], "goal": topic["goal"], "claims": claims,
        **{k: topic[k] for k in ("practical_goal", "last_trial", "goal_status") if k in topic},
        "relations": [{key: value for key, value in item.items() if key != "quote"}
                      for item in topic["relations"] if {item["from"], item["to"]} <= visible][:3],
        "open_gaps": [{key: gap[key] for key in ("question", "criterion", "gap", "from_card", "needs_new_evidence") if key in gap}
                      for gap in topic["open_gaps"][:3]],
        "recent_checks": [{**check, "limit": check["limit"][:220]} for check in topic["checks"][:2]],
    }


def update(topic: dict, card: dict, candidates: list[dict], relation: dict | None) -> dict:
    """Фиксирует изменение. Слабый ответ остаётся попыткой, вопрос можно уточнить другим способом."""
    card_id = card["id"]
    has_claim = is_claim(card)
    claims = [old for old in topic["claims"] if old != card_id]
    if has_claim:
        claims.insert(0, card_id)
    gaps = {}
    for candidate in candidates:
        qkey = study_questions.question_key(candidate["question"])
        gaps[qkey] = {
            "question": candidate["question"], "criterion": candidate["criterion"],
            "gap": candidate["gap"], "from_card": card_id, "question_key": qkey,
        }
        if candidate.get("source_query"):
            gaps[qkey]["source_query"] = candidate["source_query"]
    for previous in topic["open_gaps"]:
        qkey = previous["question_key"]
        if qkey != card["question_key"] and qkey not in gaps:
            gaps[qkey] = previous
    if not has_claim and card["gap"] and card["question_key"] not in gaps:
        gaps[card["question_key"]] = {"question": card["question"], "criterion": card["criterion"],
                                      "gap": card["gap"], "from_card": card_id, "question_key": card["question_key"],
                                      "needs_new_evidence": True}
    checks = [{"card": card_id, "question": card["question"], "gap": card["gap"],
               "result": "есть опора" if has_claim else "требуется другая проверка",
               "limit": card["caveat"]}]
    if (card.get("script_run") or {}).get("status") == "ok":
        checks[0].update(result="выполнен расчёт", observation=card["finding"][:480])
    checks.extend(old for old in topic["checks"] if old["card"] != card_id)
    relations = list(topic["relations"])
    if has_claim and relation and relation["from"] in claims:
        relations.insert(0, {**relation, "to": card_id})
    if goal := card.get("practical_goal"):
        topic = {**topic, "practical_goal": goal}
    if card.get("goal_status"):
        topic = {**topic, "goal_status": card["goal_status"]}
    if trial := card.get("practical_trial"):
        obs = trial["outcome"]
        topic = {**topic, "last_trial": {"card":card_id, "status":obs["status"], "reason":obs["reason"],
                                         "missing":obs["missing"], "next":card.get("caveat"),
                                         "parent":card.get("parent"), "observed_at":obs.get("received_at")}}
    return {**topic, "goal": topic["goal"] or card["goal"], "claims": claims[:MAX_CLAIMS],
            "open_gaps": list(gaps.values())[:MAX_GAPS], "checks": checks[:MAX_CHECKS],
            "relations": relations[:MAX_RELATIONS], "updated": card["finished"]}
