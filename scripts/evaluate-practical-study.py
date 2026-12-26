#!/usr/bin/env python3
"""Controlled Study replay. The same driver can import an untouched older app snapshot."""
import argparse
import asyncio
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from collections import Counter
from contextlib import ExitStack
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app" / "heather"))
import study_practical_replay as fixtures


class Planner:
    """Fixed fixture agent. Learns field names only from supplied table metadata.

    Only the request, source address, and current time are visible here. In particular
    the oracle, source rows and target case ID are unavailable to the decision policy.
    """
    def __init__(self, keyset, subject, kind, url, clock):
        self.keys, self.subject, self.kind, self.url = list(keyset), subject, kind, url
        self.clock = clock
        self.calls = []
        self.received = False

    async def __call__(self, prompt, *, json_schema, **_):
        data = json.loads(prompt.split("Входные данные (JSON):\n", 1)[1])
        props = json_schema["properties"]
        defaults = {"string": "", "array": [], "object": {}, "boolean": False, "number": 0}
        answer = {field: defaults.get(props[field].get("type"), "") for field in json_schema["required"]}
        spec = {"kind": self.kind, "keys": self.keys}
        hypothesis = re.search(r"ожидаемый выпуск ([A-Z0-9.-]+)", self.subject)
        if hypothesis:
            spec["expect"] = {"equals": hypothesis[1]}
        question = f"Как проверить {self.subject} для {', '.join(self.keys)}?"
        criterion = "Получить измерение по каждому запрошенному коду и отдельно указать пробелы."
        stage = "plan"
        columns = self.columns(data)
        if columns:
            for key, values in (("SECID", ["BID", "OFFER"]), ("sku", ["version"]), ("part", ["release"])):
                if key in columns and all(v in columns for v in values):
                    spec.update(key_field=key, value_fields=values)
                    if key == "SECID":
                        spec.update(time_field="updated", mode_field="mode", mode_value="normal", max_age_seconds=90)
                        if "окне" in self.subject:
                            spec["window_table"] = "schedule"
                    break
        if "action" in props:
            stage = "tool_choice"
            action = "dataset" if not data.get("previous_actions") else "research"
            answer.update(action=action, url=self.url, text="", why="Проверить публичную таблицу.")
        elif "finding" in props:
            stage = "review"
            excerpts = data.get("source_excerpts") or []
            first = excerpts[0] if excerpts else {}
            # The old planner is allowed to interpret actual sampled rows too.
            # Data that was withheld by an adapter remains unknown.
            observation = self.read_samples(first.get("text", ""))
            answer.update(finding=("Измерение " + json.dumps(observation, ensure_ascii=False, separators=(",", ":"))
                                   if observation else "Для результата не хватает наблюдаемых строк."),
                          caveat="Только текущий ответ источника.", source=first.get("url", ""),
                          evidence=first.get("text", "")[:100],
                          scope="Только измеренные ключи в текущем ответе.",
                          coverage="достаточно" if observation else "неясно",
                          applicability="подходит" if observation else "неясно")
        else:
            stage = "schema" if columns else "plan"
            answer.update(question=question, criterion=criterion, goal=self.subject, gap="Нужны проверенные строки.",
                          source_url=self.url, source_route="console", source_why="Доступна публичная таблица.",
                          source_query="публичная выгрузка", trial_spec=spec,
                          practical_goal={"kind":"hypothesis" if hypothesis else "collection", "result":self.subject, "acceptance":criterion,
                                          "capability":"Можно прочитать общий источник.", "blocker":"Неизвестны значения.",
                                          "decision":"Вернуть измеренное и перечислить пробелы.",
                                          "next_step":"Проверить строки по их ключам."})
        begin = time.perf_counter()
        answer = {k:v for k,v in answer.items() if k in props}
        self.calls.append({"stage":stage, "after_source":self.received, "at":begin})
        return {"data": answer}

    @staticmethod
    def columns(data):
        found = set()
        def visit(node):
            if isinstance(node, dict):
                for k, v in node.items():
                    if k in ("columns", "source_fields", "sample_columns") and isinstance(v, list):
                        found.update(x for x in v if isinstance(x, str))
                    elif k not in ("previous", "related_public_lessons", "session_activity", "topic_context"):
                        visit(v)
            elif isinstance(node, list):
                for row in node:
                    visit(row)
        visit(data)
        return found

    def read_samples(self, text):
        try:
            decoder = json.JSONDecoder()
            _, idx = decoder.raw_decode(text)
            sample = json.loads(text[idx:].strip())
            columns, rows = sample["columns"], sample["rows"]
        except (KeyError, ValueError, TypeError):
            return {}
        measured, seen = {}, set()
        for values in rows:
            row = dict(zip(columns, values))
            key_name = next((k for k in ("sku", "part", "SECID") if k in row), None)
            key = row.get(key_name)
            if key not in self.keys:
                continue
            seen.add(key)
            if key_name == "SECID":
                try:
                    low, high = float(row["BID"]), float(row["OFFER"])
                    stamp = float(row["updated"])
                except (KeyError, TypeError, ValueError):
                    continue
                if high >= low > 0 and 0 <= self.clock()-stamp <= 90 and row.get("mode") == "normal":
                    measured[key] = high-low
            else:
                field = "version" if key_name == "sku" else "release"
                if row.get(field):
                    measured[key] = {field: row[field]}
        if not seen:
            return {}
        missing = [k for k in self.keys if k not in measured]
        return {"status":("partial" if measured else "blocked") if missing else "passed",
                "observations":measured, "missing":missing}


async def single(case, *, mode="hidden", lesson=None):
    from heather import config, study
    from heather.store import Store
    from tests.fakecore import make_core
    with tempfile.TemporaryDirectory(prefix="heather-study-arm-") as folder, ExitStack() as stack:
        path = Path(folder)
        stack.enter_context(patch.object(tempfile, "tempdir", folder))
        for name in ("HOME", "MEMORY", "MODULES", "DIARY", "STATE", "PREFS", "DB", "RUNTIME", "CTL_SOCK"):
            stack.enter_context(patch.object(config, name, path / name.lower()))
        stack.enter_context(patch.object(config, "DEV", False))
        now = fixtures.NOW
        clock = lambda: now
        core = make_core(stopping=True)
        db = Store(path / "arm.sqlite")
        core.store = db
        stack.callback(db._db.close)
        core.study = study.Study(core, clock=clock)
        core.prefs.update(study_console=True, auto_quiet_from="00:00", auto_quiet_to="00:00",
                          memory_meta_learning=False)
        core.autorun.step_clock = clock
        core.autorun.plans = path / "plans"
        # Fixed small inputs. Run exactly the same parser in both arms on one thread.
        # This also makes the driver usable where Unix socketpair writes are denied.
        async def inline(function, *args, **kwargs):
            return function(*args, **kwargs)
        stack.enter_context(patch.object(asyncio, "to_thread", inline))
        neutral = {"id":"neutral", "question":"Как поливать растение бегонию?",
                   "question_key":"поливать растение бегонию", "method":"Полив при высыхании.",
                   "source":"https://example.net/plant", "practice":"Измерить влажность.",
                   "finished": fixtures.NOW-3600, "confidence":"средняя", "finding":"Нужен осмотр почвы."}
        db.finish_study("fixture", {}, neutral)
        if lesson:
            db.finish_study("fixture", {}, lesson)
        seeded = {r["id"] for r in db.study_cards(5)}
        planner = Planner(case.keys, case.subject, case.kind, case.url, clock)
        stats, model_time, tool_time = Counter(), [], []
        deliveries = set()
        def read_cards(query, **kwargs):
            cards = search(query, **kwargs)
            if mode == "diagnostic" and lesson and kwargs["applicable"]:
                cards = [lesson, *[c for c in cards if c["id"] != lesson["id"]]][:kwargs["limit"]]
            if kwargs["applicable"]:
                deliveries.update(c["id"] for c in cards)
            return cards
        search = db.study_search
        stack.enter_context(patch.object(db, "study_search", side_effect=read_cards))
        async def model(*args, **kwargs):
            start = time.perf_counter()
            response = await planner(*args, **kwargs)
            model_time.append(time.perf_counter()-start)
            return response
        async def fixture_input(url, cache):
            start = time.perf_counter()
            stats["public_read"] += 1
            if url != case.url:
                return None, {"status":"invalid_url"}
            if cache is not None and url in cache:
                stats["cache_hit"] += 1
                return cache[url], {"reused":True}
            body = case.bytes_at(now)
            planner.received = body is not None
            if body is not None and cache is not None:
                cache[url] = body
            tool_time.append(time.perf_counter()-start)
            return body, {"reused":False} if body is not None else {"status":"network_error"}
        async def rpc(name, _):
            stats[name] += 1
            return False, "Изолированный источник недоступен.", {}
        stack.enter_context(patch.object(study.claude, "oneshot", side_effect=model))
        stack.enter_context(patch.object(study.study_console, "_input", side_effect=fixture_input))
        wire = stack.enter_context(patch.object(study.modules, "ModuleTools"))
        wire.return_value.__aenter__.return_value.call_structured = rpc
        stack.enter_context(patch.object(study.study_video, "available", return_value=False))
        stack.enter_context(patch.object(study.study_sources, "browser_ready", return_value=False))
        await core.user_message("Приступай к самообучению по теме " + case.direction, [])
        states, waits, source_wait, active, selected = [], [], 0, 0.0, set()
        card = {}
        old = {}
        for i in range(fixtures.STEP_BUDGET):
            start = time.perf_counter()
            task = core.study.tick(via_autorun=True)
            if task is not None:
                await asyncio.wait_for(task, timeout=3)
            active += time.perf_counter()-start
            state = core.study.state()
            states.append(state.get("phase", ""))
            pending = state.get("pending") or {}
            if lesson and lesson["id"] in pending.get("related_lessons", []):
                deliveries.add(lesson["id"])
            completed = [c for c in db.study_cards(5) if c["id"] not in seeded]
            if completed:
                card = completed[0]
                practical = card.get("practical_trial") or {}
                if practical or (card.get("finding", "").startswith("Измерение ")):
                    break
                old = card
                break
            future = state.get("trial_waits") or []
            if future:
                resume = future[0].get("resume_at", 0)
                if resume > now:
                    waits.append(resume)
                    source_wait += resume-now
                    now = resume
                    continue
            now += 30
        practical = card.get("practical_trial") or {}
        selected.update(practical.get("lessons") or [])
        outcome = practical.get("outcome") or {}
        if not outcome and card.get("finding", "").startswith("Измерение "):
            try:
                outcome = json.loads(card["finding"].removeprefix("Измерение "))
            except ValueError:
                pass
        correct = fixtures.verdict(case, outcome, waits)
        false_values = any(key not in case.expected or value != case.expected[key]
                           for key, value in outcome.get("observations", {}).items())
        return {"case":case.name, "split":case.split, "mode":mode, "completed_measurement":True,
                "correct":correct, "false_success":false_values or (outcome.get("status") == "passed" and not correct),
                "unjustified_refusal":outcome.get("status") in ("blocked", "deferred") and bool(case.expected) and not correct,
                "delivered":int(bool(lesson and lesson["id"] in deliveries)),
                "selected":int(bool(lesson and lesson["id"] in selected)), "executed":int(bool(stats["public_read"])),
                "returned_source":int(planner.received),
                "verified":int(bool(outcome)), "model":len(planner.calls), "tool":sum(stats.values())-stats["cache_hit"],
                "calls_by_stage":dict(Counter(c["stage"] for c in planner.calls)),
                "model_after_source":dict(Counter(c["stage"] for c in planner.calls if c["after_source"])),
                "model_ms_after_source": round(1000*sum(t for c,t in zip(planner.calls, model_time) if c["after_source"]), 3),
                "tools":dict(stats), "active_ms":round(1000*active,3), "source_compute_ms":round(1000*sum(tool_time),3),
                "source_wait_simulated_seconds":source_wait, "scheduler_gap_simulated_seconds":max(0, i-len(waits))*30,
                "disabled_seconds":0, "owner_interventions":0,
                "status":outcome.get("status", "unverified"), "observed":outcome.get("observations", {}),
                "missing":outcome.get("missing", []), "violated":outcome.get("violated", []),
                "waits":waits, "states":states,
                "reason":outcome.get("reason", old.get("finding", ""))}, card


def aggregate(rows):
    fields = ("correct", "false_success", "unjustified_refusal", "delivered", "selected", "executed", "verified",
              "returned_source", "model", "tool", "active_ms", "model_ms_after_source",
              "source_wait_simulated_seconds", "scheduler_gap_simulated_seconds", "disabled_seconds", "owner_interventions")
    return {**{f:round(sum(r[f] for r in rows.values()),3) for f in fields}, "eligible":len(rows)}


async def run(args):
    from heather import study
    selected = [c for c in fixtures.cases() if not args.case or c.name in args.case]
    if not selected or (args.case and set(args.case)-{c.name for c in selected}):
        raise SystemExit("Unknown or empty set of cases")
    result, training, training_cost = {}, {}, {}
    for mode in args.arm or ("hidden","natural","diagnostic"):
        rows = result[mode] = {}
        for case in selected:
            lesson = None
            if mode != "hidden":
                market = case.kind == "difference"
                if market not in training:
                    seed, card = await single(fixtures.training_case(market=market))
                    training[market] = card if seed["correct"] else None
                    training_cost["market" if market else "parts"] = {
                        k: seed[k] for k in ("correct", "tool", "model", "active_ms")}
                lesson = training[market]
            rows[case.name], _ = await single(case, mode=mode, lesson=lesson)
    output = {"fixture_version":1, "model":"fixed synthetic planner; no external model", "budget_ticks":fixtures.STEP_BUDGET,
              "build":str(Path(study.__file__).resolve()), "training":training_cost, "runs":result, "summary":{k:aggregate(v) for k,v in result.items()}}
    if "natural" in result and "hidden" in result:
        output["paired_memory"] = fixtures.paired(result["hidden"], result["natural"])
    return output


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--baseline-app", type=Path, help="untouched baseline app directory")
    cli.add_argument("--app", type=Path, default=ROOT / "app")
    cli.add_argument("--manifest", action="store_true", help="print fixture acceptance criteria without running")
    cli.add_argument("--arm", choices=("hidden","natural","diagnostic"), action="append")
    cli.add_argument("--case", action="append")
    cli.add_argument("--compact", action="store_true", help="print aggregate numeric results only")
    args = cli.parse_args()
    if args.manifest:
        print(json.dumps({"ticks":fixtures.STEP_BUDGET, "clock":fixtures.NOW, "cases":[
            {"id":c.name, "split":c.split, "status":c.status, "observations":c.expected,
             "missing":sorted(set(c.keys)-c.expected.keys()), "resume_at":fixtures.NOW+300 if c.scheduled else None}
            for c in fixtures.cases()]}, ensure_ascii=False, indent=2))
        return
    sys.path.insert(0, str(args.app.resolve()))
    if not (args.app / "heather" / "study.py").is_file():
        cli.error("--app must contain heather/study.py")
    baseline_command = None
    if args.baseline_app:
        baseline_command = [sys.executable, "-I", "-B", __file__, "--app", str(args.baseline_app),
                            "--arm", "hidden"]
        for key in args.case or []:
            baseline_command.extend(("--case", key))

    inside_arm = True

    def protect(event, _args):
        if event in ("socket.connect", "socket.sendto", "socket.getaddrinfo"):
            raise PermissionError("fixture process has no network access")
        if inside_arm and event in ("os.system", "os.posix_spawn", "os.exec", "os.fork", "subprocess.Popen"):
            raise PermissionError("fixture process cannot launch an external tool")
    sys.addaudithook(protect)
    output = asyncio.run(run(args))
    inside_arm = False
    if baseline_command:
        bench = subprocess.run(baseline_command, check=True, capture_output=True, text=True, timeout=100)
        baseline = json.loads(bench.stdout)
        output["baseline"] = baseline
        if "hidden" in output["runs"]:
            output["paired_code"] = fixtures.paired(baseline["runs"]["hidden"], output["runs"]["hidden"])
    if args.compact:
        output = {k:v for k,v in output.items() if k in ("summary", "paired_memory", "paired_code", "fixture_version")}
    print(json.dumps(output, ensure_ascii=False, indent=2))

if __name__ == "__main__":
    main()
