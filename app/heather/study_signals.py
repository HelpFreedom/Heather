"""Pick a learnable skill from local work. Planner input contains only public labels and counts."""

from __future__ import annotations

import hashlib
import logging
import re
import sqlite3
import time
from collections import Counter, defaultdict

from . import session_activity, study_questions
from .study_outcomes import REPLY_WINDOW, reply_outcome


LOOKBACK = 14 * 86400
log = logging.getLogger("heather.study")
SLOW_TOOL_SECONDS = 30
TOOL_EVENT = "study.work_turn"
LOCAL = re.compile(r"на этот раз|только (?:сейчас|в эт\w+|для эт\w+)|для (?:этой|данной) задачи|в этот раз")
PREFERENCE = re.compile(r"\b(?:всегда|впредь|предпочитаю|по умолчанию|запомни.{0,24}(?:нужно|хочу|чтобы))\b")
MANUAL = re.compile(r"(?:пришлось|вынужден\w*) .{0,36}(?:додел|исправ|свер|перепровер|вручную)|"
                    r"\b(?:сам(?:а)?|вручную) (?:вс[её] )?(?:доделал|исправил|перепроверил|сверил)|"
                    r"\b(?:доделал|исправил|сверил)\w* вручную")
ERROR = re.compile(r"\b(?:неверно|неправильно|перепутал\w*|пропущен\w*|"
                   r"пропустил\w*|снова (?:сбой|ошибк\w*|не (?:работает|получилось))|"
                   r"ошибка повторилась)\b")
SEVERE = re.compile(r"\b(?:потерял[аи]?|потерян\w*|утерян\w*|удалил[аи]? по ошибке) "
                    r"(?:все |важные |исходные )?(?:данные|файлы|записи)|ошибка привела к потере")
HYPOTHETICAL = re.compile(r"\b(?:если|может|могла|риск|иначе|чтобы|не потерял|не потерян)")
ANOTHER = re.compile(r"\b(?:в (?:нов\w+|друг\w+|следующ\w+)|на (?:нов\w+|друг\w+))\b")
WORK_REQUEST = re.compile(r"^(?:пожалуйста[, ]+)?(?:проверь|сверь|собери|сравни|обработай|"
                          r"исправь|подготовь|сопоставь|рассчитай|посчитай)\b")
WEIGHTS = {"serious_error": 8, "owner_rework": 4, "factual_error": 3,
           "tool_error": 2, "slow_success": 2, "preference": 2}
DESCRIPTIONS = {"serious_error": "ошибка с наблюдаемой потерей данных",
                "owner_rework": "приходилось вручную доделывать шаг",
                "factual_error": "владелец исправлял результат",
                "tool_error": "инструмент возвращал ошибку",
                "slow_success": "удачная операция занимала много времени",
                "preference": "владелец выразил устойчивое предпочтение"}


def classify(text: str) -> str:
    phrase = " ".join(text.casefold().replace("ё", "е").split())
    if SEVERE.search(phrase) and not HYPOTHETICAL.search(phrase):
        return "serious_error"
    if MANUAL.search(phrase):
        return "owner_rework"
    if (not phrase.endswith("?") and not HYPOTHETICAL.search(phrase) and ERROR.search(phrase)
            or reply_outcome(text) == "error"):
        return "factual_error"
    if LOCAL.search(phrase):
        return "local_preference"
    if PREFERENCE.search(phrase):
        return "preference"
    return "success" if reply_outcome(text) == "success" else ""


def observe_tools(store, message_id: int, results: list[tuple[bool, float]]) -> None:
    """One summary per owner turn. Never store a tool's arguments, output or URL."""
    if not results:
        return
    kind = ("tool_error" if any(failed for failed, _ in results)
            else "slow_success" if max(elapsed for _, elapsed in results) >= SLOW_TOOL_SECONDS
            else "ordinary_tool")
    store.observe_study_work_turn(message_id, kind)


async def observe_stream(events, store, message_id):
    """Keep completed tool observations even if the model connection fails before the final reply."""
    starts = {}
    results = []
    try:
        async for ev in events:
            if ev["kind"] == "tool" and ev.get("final") and ev.get("id"):
                starts.setdefault(ev["id"], time.monotonic())
            elif ev["kind"] == "tool_result" and (start := starts.pop(ev.get("id"), None)) is not None:
                results.append((bool(ev.get("error")), time.monotonic() - start))
            yield ev
    finally:
        try:
            observe_tools(store, message_id, results)
        except sqlite3.Error:
            log.warning("не удалось учесть результат инструментов для самообучения")


def opportunities(store, now: float, *, active=(), direction="") -> list[dict]:
    """Rank independent episodes; ordinary and explicitly successful work reduce urgency."""
    turns, covered = store.study_work_history(now - LOOKBACK)
    tool_observations = {}
    priorities = {"ordinary_tool": 1, "slow_success": 2, "tool_error": 3}
    for row in turns:
        mid, kind = row.get("message_id"), row.get("kind")
        if isinstance(mid, int) and priorities.get(kind, 0) > priorities.get(tool_observations.get(mid), 0):
            tool_observations[mid] = kind
    episodes = defaultdict(dict)
    required = study_questions.focus_of(direction)
    explicit = ""
    if direction and not required:
        public_key = " ".join(direction.casefold().split()).encode()
        explicit = "explicit/" + hashlib.sha256(public_key).hexdigest()[:20]
    last = None
    last_text = ""
    seen = set()
    rejected = session_activity.rejected_ids(store)
    for row in store.messages(limit=240):
        if row["id"] in rejected:
            last, last_text = None, ""
            continue
        if (last and row["role"] == "heather" and row.get("source") in ("chat", "deep")
                and 0 <= row["ts"] - last["ts"] <= REPLY_WINDOW):
            episodes[last["focus"]][last["task_id"]]["replied"] = True
        if row["role"] != "user" or not 0 <= now - row["ts"] <= LOOKBACK:
            continue
        if row.get("source", "chat") not in ("chat", "voice") or row.get("attachments"):
            last, last_text = None, ""
            continue
        text = row["text"][:1600]
        normalized = " ".join(text.casefold().split())
        focus = study_questions.focus_of(text)
        if explicit and study_questions.shares_direction_terms(direction, text):
            focus = explicit
        kind = classify(text)
        follows = bool(last and 0 <= row["ts"] - last["ts"] <= REPLY_WINDOW)
        if not focus and kind and follows:
            focus = last["focus"]
        if not focus and WORK_REQUEST.match(normalized):
            # We can learn to check the work without disclosing the unrecognized subject.
            focus = "verification"
        if not focus:
            last = None
            last_text = ""
            continue
        if normalized == last_text and follows:
            continue
        same_task = follows and focus == last["focus"] and bool(kind) and not ANOTHER.search(text.casefold())
        task_id = last["task_id"] if same_task else row["id"]
        if last and not same_task and normalized != last_text:
            prior = episodes[last["focus"]][last["task_id"]]
            if prior.get("replied") and not prior["signals"]:
                prior["no_correction"] = True
        last = {"task_id": task_id, "ts": row["ts"], "focus": focus}
        last_text = normalized
        if (task_id, normalized) in seen:
            continue
        seen.add((task_id, normalized))
        observation = episodes[focus].setdefault(task_id, {"signals": {}, "success": False,
                                                           "anchors": set(), "products": set()})
        observation["anchors"].update(key for key, anchor in study_questions.WORK_ANCHORS.items()
                                      if anchor.focus == focus and anchor.matches(text))
        products = study_questions.WORK_PRODUCTS.get(focus, {})
        observation["products"].update(products[word] for word in study_questions.words(text) if word in products)
        if kind == "success":
            observation["success"] = True
        for signal in (kind, tool_observations.get(row["id"])):
            if signal in WEIGHTS:
                observation["signals"][signal] = row["id"]
            elif signal == "ordinary_tool":
                observation["success"] = True

    skills = defaultdict(list)
    for focus, tasks in episodes.items():
        if direction and focus != (required or explicit):
            continue
        explicit_anchors = {key for key, value in study_questions.WORK_ANCHORS.items()
                            if value.focus == focus and value.matches(direction)}
        for task in tasks.values():
            anchor = next((k for k in study_questions.WORK_ANCHORS if k in task["anchors"]), "")
            if not explicit_anchors or anchor in explicit_anchors:
                skills[focus, anchor].append(task)
    active_focus = {study_questions.focus_of(row) for row in active}
    ranked = []
    for (focus, anchor), tasks in skills.items():
        counts = Counter()
        good = 0
        no_correction = 0
        through = 0
        products = set()
        for task in tasks:
            fresh = {key: mid for key, mid in task["signals"].items() if mid > covered.get((focus, anchor), 0)}
            if not fresh:
                good += int(task["success"])
                no_correction += int(bool(task.get("no_correction")))
                continue
            strongest = max(fresh, key=WEIGHTS.get)
            counts[strongest] += 1
            products.update(task["products"])
            through = max(through, *fresh.values())
        if not counts:
            continue
        # One serious loss, manual repair or durable preference can justify a cheap local test.
        # Lower-confidence tool signals and ordinary corrections need independent recurrence.
        if sum(counts.values()) == 1 and not any(counts[k] for k in ("serious_error", "owner_rework", "preference")):
            continue
        cost = 1 if anchor else 3
        weighted = sum(WEIGHTS[key] * count for key, count in counts.items())
        score = (weighted + int(focus in active_focus) * 2) / cost + WEIGHTS["serious_error"] * counts["serious_error"]
        # An uneventful hand-off is weaker evidence than an observed successful operation.
        score *= (1 + sum(counts.values()) / len(tasks)) / (1 + (good + 0.5 * no_correction) / len(tasks))
        primary = max(counts, key=lambda key: WEIGHTS[key] * counts[key])
        ranked.append({"focus": focus, "through": through, "anchor": anchor, "kind": primary,
                       "subject": next(iter(products)) if len(products) == 1 else "",
                       "episodes": sum(counts.values()), "opportunities": len(tasks), "succeeded": good,
                       "without_correction": no_correction,
                       "explanation": DESCRIPTIONS[primary], "score": round(score, 3)})
    return sorted(ranked, key=lambda item: (-item["score"], -item["through"], item["focus"]))
