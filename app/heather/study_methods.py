"""Bounded measurements of research routes and a paired local dataset replay."""

from __future__ import annotations

import asyncio
import json
import statistics
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

from . import study_dataset

WINDOW = 60
REPORT_INTERVAL = 6
REPLAY_VERSION = 1
PRACTICAL_REPLAY_COOLDOWN = 86400
PRACTICAL_REPLAY_TIMEOUT = 12


def prefer_dataset(state: dict) -> bool:
    methods = state.setdefault("method_learning", {"total": 0, "runs": []})
    replay = methods.get("replay", {})
    if replay.get("version") != REPLAY_VERSION:
        replay = methods["replay"] = paired_replay()
    return replay["prefer_dataset"]


def record(state: dict, pending: dict, card: dict, applicable: bool) -> bool:
    work = pending.get("source_work") or {}
    agent = work.get("browser_agent") or {}
    calls = pending.get("method_calls") or {}
    research = card.get("research") or {}
    actions = agent.get("actions") or work.get("actions") or []
    routes = Counter(row[0] for row in actions if len(row) >= 3 and row[2] == "ok")
    route = research.get("first_verified") or research.get("direct_route") or (
        "dataset" if routes["dataset"] else "parallel" if work.get("route") == "parallel" else "study")
    observation = agent.get("dataset_observation") or {}
    trial = card.get("practical_trial") or {}
    row = {
        "route": route, "task": "dataset" if routes["dataset"] or pending.get("data_url") else "research",
        "seconds": round(max(0, card["finished"] - pending["created"]), 2),
        "first_verified_seconds": pending.get("first_verified_seconds"),
        "applicable": applicable, "observed_rows": observation.get("rows", 0),
        "missing_keys": len(observation.get("missing_from_response", ())),
        "missing_fields": len(observation.get("missing_fields", ())),
        "unobserved_years": len(observation.get("unobserved_years", ())),
        "actions": len(actions), "model": calls,
        "reused_reviews": pending.get("reused_reviews", 0),
        "trial_status": (trial.get("outcome") or {}).get("status"),
        "operation": (trial.get("spec") or {}).get("kind"),
        "counterexample": bool((trial.get("outcome") or {}).get("hypothesis_rejected")),
        "window": bool((trial.get("spec") or {}).get("window_table")),
        "unavailable": (trial.get("outcome") or {}).get("error") in ("network_error", "unavailable", "timeout"),
        "retrieved_method": bool(trial.get("retrieved") or pending.get("related_lessons")),
        "selected_method": bool(trial.get("lessons")),
    }
    methods = state.setdefault("method_learning", {"total": 0, "runs": []})
    methods["total"] += 1
    methods["runs"] = (methods["runs"] + [row])[-WINDOW:]
    if methods["total"] % REPORT_INTERVAL:
        return False
    recent = methods["runs"][-REPORT_INTERVAL:]
    methods["summary"] = summary(recent)
    reason = replay_reason(recent)
    now = card["finished"]
    if (reason and not methods.get("practical_replay_requested")
            and now >= methods.get("practical_replay_last", -PRACTICAL_REPLAY_COOLDOWN) + PRACTICAL_REPLAY_COOLDOWN):
        methods["practical_replay_requested"] = {"reason": reason, "at": now,
                                                 "case": comparable_case(recent)}
    methods["replay"] = paired_replay()
    return True


def replay_reason(rows: list[dict]) -> str:
    """Scope a paired test to practical table work; quiet months are not failures."""
    applicable = [r for r in rows if r.get("task") == "dataset" or r.get("trial_status")]
    if sum(r.get("trial_status") in ("blocked", "failed") and not r.get("counterexample") for r in applicable) >= 2:
        return "повторные неудачные пробы"
    if any(sum(v.get("calls", 0) for v in r.get("model", {}).values()
               if isinstance(v, dict)) >= 3 for r in applicable):
        return "несколько модельных разборов в одной ветке"
    if sum(bool(r.get("retrieved_method") and not r.get("selected_method")) for r in applicable) >= 2:
        return "неясная польза выданных приёмов"
    return ""


def comparable_case(rows: list[dict]) -> str:
    """Send only a fixed scenario name to the child, never keys or source names."""
    for row in reversed(rows):
        if row.get("unavailable"):
            return "source-offline"
        if row.get("window"):
            return "future-window"
        if row.get("operation") == "difference":
            return "empty-fragment" if row.get("trial_status") == "blocked" else "spread-13"
        if row.get("operation") == "fields":
            return "parts-incomplete" if row.get("trial_status") in ("partial", "blocked") else "parts-new-keys"
    return "parts-new-keys"


async def run_requested_replay(study, state: dict) -> bool:
    """One small local pairing in a disposable process. No prompts or live task IDs cross over."""
    methods = state.get("method_learning", {})
    request = methods.get("practical_replay_requested")
    if not request or state.get("pending") or study.core.prefs.get("memory_meta_learning") is not True:
        return False
    script = Path(__file__).resolve().parents[2] / "scripts" / "evaluate-practical-study.py"
    case = request.get("case", "parts-new-keys")
    if case not in {"source-offline", "future-window", "empty-fragment", "spread-13", "parts-incomplete", "parts-new-keys"}:
        case = "parts-new-keys"
    report = {"reason": request["reason"], "sample": "synthetic", "case": case, "at": study.clock()}
    process = None
    try:
        with tempfile.TemporaryDirectory(prefix="heather-method-replay-") as directory:
            process = await asyncio.create_subprocess_exec(
                sys.executable, "-I", "-B", script, "--arm", "hidden", "--arm", "natural",
                "--case", case, "--compact",
                cwd=directory, env={"HOME":directory, "TMPDIR":directory, "LANG":"C.UTF-8", "PATH":"/usr/bin"},
                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL)
            async with asyncio.timeout(PRACTICAL_REPLAY_TIMEOUT):
                stdout, _ = await process.communicate()
            if process.returncode or len(stdout) > 12_000:
                raise ValueError("incomplete replay")
            result = json.loads(stdout)
            report.update(status="complete", summary=result["summary"], paired=result["paired_memory"])
    except (TimeoutError, OSError, ValueError, KeyError):
        report["status"] = "unavailable"
    finally:
        if process is not None and process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.wait()
    # Owner may have stopped Study or changed direction while the child was running.
    fresh = study.state()
    methods = fresh.get("method_learning", {})
    if methods.get("practical_replay_requested") == request:
        methods.pop("practical_replay_requested")
        methods["practical_replay_last"] = study.clock()
        methods["practical_replay"] = report
        from .study import KEY
        study.store.set(KEY, fresh)
    return True


def summary(rows: list[dict]) -> list[dict]:
    report = []
    for task, route in dict.fromkeys((row["task"], row["route"]) for row in rows):
        group = [row for row in rows if (row["task"], row["route"]) == (task, route)]
        verified = [row["first_verified_seconds"] for row in group if row["first_verified_seconds"] is not None]
        report.append({"task": task, "route": route, "runs": len(group),
                       "applicable": sum(row["applicable"] for row in group),
                       "median_seconds": round(statistics.median(row["seconds"] for row in group), 2),
                       "median_first_verified_seconds": round(statistics.median(verified), 2) if verified else None})
    return report


def paired_replay() -> dict:
    """Compare successive previews and one local scan on the same labelled synthetic tables."""
    scores = {name: {"correct": 0, "reads": 0} for name in ("preview", "dataset")}
    cases = [
        (("N-7", "N-29"), {"n-7", "n-29"}),
        (("N-2", "N-11"), {"n-2", "n-11"}),
        (("N-12", "absent"), {"n-12"}),
        (("absent",), set()),
    ]
    csv_content = ("id,published_at,value\n" + "".join(f"N-{i},2025-04-10,{i}\n" for i in range(1, 31))).encode()
    rows = [[f"N-{i}", "2025-04-10", i] for i in range(1, 31)]
    json_content = json.dumps({"index": {"columns": ["id", "published_at", "value"], "data": rows}}).encode()
    start = time.perf_counter()
    for content in (csv_content, json_content):
        for keys, expected in cases:
            wanted = {key.casefold() for key in keys}
            found = set()
            for offset in range(0, len(rows), 5):
                scores["preview"]["reads"] += 1
                found.update(row[0].casefold() for row in rows[offset:offset + 5] if row[0].casefold() in wanted)
                if found == wanted:
                    break
            scores["preview"]["correct"] += found == expected
            outcome = study_dataset.inspect(content, keys=keys, fields=("value",), years=("2025",))
            table = outcome.get("tables", [{}])[0]
            scores["dataset"]["reads"] += 1
            scores["dataset"]["correct"] += set(table.get("found", ())) == expected and bool(table)
    total = len(cases) * 2
    return {"version": REPLAY_VERSION, "cases": total, "synthetic": True,
            "seconds": round(time.perf_counter() - start, 4),
            "scores": scores, "prefer_dataset": scores["dataset"]["correct"] == total
            and scores["dataset"]["correct"] >= scores["preview"]["correct"]
            and scores["dataset"]["reads"] < scores["preview"]["reads"]}
