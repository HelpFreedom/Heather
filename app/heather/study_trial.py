"""Run a declared, read-only measurement against one bounded public response."""

from __future__ import annotations

import csv
import json
import math
from datetime import datetime
from decimal import Decimal, InvalidOperation
from itertools import islice
from numbers import Real

from . import study_dataset


def _name(value, limit=96):
    return (value.strip() if isinstance(value, str) and len(value) <= limit
            and value.isprintable() else "")


def _timestamp(value):
    """Unix seconds or ISO with an explicit UTC offset; never guess the source timezone."""
    if isinstance(value, Real) and not isinstance(value, bool):
        return value if 0 <= value <= 253402300799 else None
    if isinstance(value, str) and 0 < len(value) <= 40:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo:
                stamp = parsed.timestamp()
                return stamp if 0 <= stamp <= 253402300799 else None
        except (ValueError, OverflowError, OSError):
            pass
    return None


def _number(value):
    if type(value) not in (int, float, str):
        return None
    text = str(value).strip()
    if not text or len(text) > 48:
        return None
    try:
        parsed = Decimal(text)
        if parsed.is_finite() and (parsed.is_zero() or abs(parsed.adjusted()) <= 100):
            return parsed
    except InvalidOperation:
        pass
    return None


def normalize(spec: dict) -> dict:
    """Validate and canonicalize an operation. No executable expressions or URLs."""
    if not isinstance(spec, dict) or spec.get("kind") not in ("difference", "fields"):
        return {}
    allowed = {"kind", "table", "key_field", "keys", "value_fields", "time_field", "max_age_seconds",
               "mode_field", "mode_value", "start_at", "end_at", "window_table", "expect"}
    if spec.keys() - allowed:
        return {}
    contract = {"kind": spec["kind"]}
    for field in ("key_field", "table", "time_field", "window_table", "mode_field", "mode_value"):
        if field != "key_field" and spec.get(field) in (None, ""):
            continue
        if not (field_name := _name(spec.get(field))):
            return {}
        contract[field] = field_name
    if ("mode_field" in contract) != ("mode_value" in contract):
        return {}
    for field, maximum in (("keys", 50), ("value_fields", 12)):
        values = spec.get(field)
        if not isinstance(values, list) or not (1 <= len(values) <= maximum):
            return {}
        values = [_name(v) for v in values]
        if not all(values) or len(set(values)) != len(values):
            return {}
        contract[field] = sorted(values) if field == "keys" else values
    if contract["kind"] == "difference" and len(contract["value_fields"]) != 2:
        return {}
    if "max_age_seconds" in spec:
        age = spec["max_age_seconds"]
        if "time_field" not in contract or type(age) is not int or not 1 <= age <= 366 * 86400:
            return {}
        contract["max_age_seconds"] = age
    for field in ("start_at", "end_at"):
        if field in spec:
            stamp = _timestamp(spec[field])
            if stamp is None or "time_field" not in contract:
                return {}
            contract[field] = stamp
    if contract.get("end_at", math.inf) <= contract.get("start_at", -1):
        return {}
    if "expect" in spec:
        expect = spec["expect"]
        if (not isinstance(expect, dict) or len(expect) != 1
                or (contract["kind"] == "fields" and len(contract["value_fields"]) != 1)):
            return {}
        op, expected = next(iter(expect.items()))
        if op in ("min", "max"):
            if _number(expected) is None:
                return {}
        elif op != "equals" or not _value_present(expected):
            return {}
        contract["expect"] = {op: expected}
    return contract


def _value_present(value):
    if isinstance(value, str):
        return bool(_name(value, 512))
    return type(value) in (int, float, bool) and (type(value) is not float or math.isfinite(value))


def _observation(row, spec):
    values = {key: row[key] for key in spec["value_fields"]}
    if any(not _value_present(value) for value in values.values()):
        return None
    if spec["kind"] == "fields":
        return values
    low, high = (_number(v) for v in values.values())
    if low is None or high is None or low <= 0 or high < low:
        return None
    return float(high - low)


def _accept(value, expect):
    if isinstance(value, dict):
        value = next(iter(value.values()))
    op, target = next(iter(expect.items()))
    if op == "equals":
        if type(value) in (int, float) and type(target) in (int, float):
            return value == target
        return type(value) is type(target) and value == target
    number = _number(value)
    if number is None:
        return None
    return number >= _number(target) if op == "min" else number <= _number(target)


def _rows(table):
    _, columns, data = table
    if (not isinstance(columns, list) or not all(isinstance(col, str) for col in columns)
            or len(columns) != len(set(columns))):
        return
    for values in data:
        if isinstance(values, list) and len(values) == len(columns):
            yield dict(zip(columns, values))


def _window(tables, name, spec):
    matches = [t for t in tables if t[0] == name]
    if len(matches) != 1:
        return None
    rows = list(islice((row for row in _rows(matches[0]) if "mode_field" not in spec
                        or row.get(spec["mode_field"]) == spec["mode_value"]), 2))
    if len(rows) == 1:
        start, end = (_timestamp(rows[0].get(k)) for k in ("starts_at", "ends_at"))
        if start is not None and end is not None and start < end:
            return start, end
    return None


def _cursor(tables, name):
    matches = [t for t in tables if t[0] == name + ".cursor"]
    if len(matches) != 1:
        return None
    rows = list(islice(_rows(matches[0]), 2))
    if len(rows) != 1:
        return None
    offset, total, size = (rows[0].get(k) for k in ("INDEX", "TOTAL", "PAGESIZE"))
    if all(type(v) is int for v in (offset, total, size)) and 0 <= offset <= total and size > 0:
        return offset, total, size
    return None


def evaluate(content: bytes, spec: dict, *, now: float, received_at: float | None = None) -> dict:
    """Evaluate one bounded public document using an explicit data contract."""
    return evaluate_pages([content], spec, now=now, received_at=received_at)


def chat_view(outcome: dict, limit: int) -> dict:
    """Bound model context; the complete measured result stays attached to the attempt in SQLite."""
    def size(obj):
        return len(json.dumps(obj, ensure_ascii=False))

    if size(outcome) <= limit:
        return outcome
    if outcome.get("status") == "needs_schema":
        view = {k: v for k, v in outcome.items() if k != "available_tables"}
        view.update(available_tables=[], truncated=True)
        for table in outcome["available_tables"]:
            brief = {"table": table["table"], "columns": table["columns"][:48]}
            if size(view) + size(brief) < limit:
                view["available_tables"].append(brief)
        return view
    observations = outcome.get("observations") or {}
    view = {k: outcome[k] for k in ("status", "reason", "trial_id", "source", "checked_at", "received_at",
                                     "conditions", "window", "resume_at", "expires_at", "missing", "transfer")
            if k in outcome}
    view.update(measured_count=len(observations), violated_count=len(outcome.get("violated", [])),
                observations={}, truncated=True, note="Показана часть результата. Все измерения сохранены в проверке.")
    used = size(view)
    for key, value in observations.items():
        needed = size({key: value})
        if used + needed <= limit:
            view["observations"][key] = value
            used += needed
    return view


def evaluate_pages(pages: list[bytes], spec: dict, *, now: float,
                   received_at: float | list[float] | None = None) -> dict:
    """Check a contiguous sequence of pages, accepting only compatible continuations.

    Retain already observed measurements if the source changes schema, window or cursor.
    Any reported offset comes from the cursor of the last accepted response.
    """
    spec = normalize(spec)
    initial = {"status": "blocked", "observations": {}, "source_times": {}, "missing": list(spec.get("keys", [])),
               "rejected": {}, "violated": [], "checked_at": _timestamp(now), "received_at": None,
               "reason": "Нужен допустимый критерий проверки данных."}
    if not spec or initial["checked_at"] is None:
        return initial
    initial["conditions"] = {key: spec[key] for key in ("kind", "value_fields", "time_field", "max_age_seconds",
                                                       "mode_field", "mode_value", "start_at", "end_at", "expect")
                             if key in spec}
    initial["reason"] = "Ответ источника не содержит читаемой таблицы."
    if not isinstance(pages, list) or not 1 <= len(pages) <= 8:
        return initial
    given = received_at if isinstance(received_at, list) else [received_at] * len(pages)
    times = [_timestamp(value) for value in given]
    if (len(given) != len(pages) or received_at is not None
            and (any(t is None or t > initial["checked_at"] for t in times)
                 or times != sorted(times))):
        initial["reason"] = "Некорректные отметки времени получения страниц."
        return initial
    initial["received_at"] = times[0]
    result = initial
    segments = []
    columns = None
    first_window = None
    first_cursor = None
    for i, content in enumerate(pages):
        if not isinstance(content, bytes) or not content:
            break
        try:
            tables = study_dataset.tables(content)
        except study_dataset.DatasetLimit:
            result["reason"] = "Превышен объём обработки таблицы. Нужна меньшая страница выгрузки."
            break
        except (UnicodeError, ValueError, csv.Error, RecursionError):
            break
        if i == 0:
            result = _evaluate_tables(tables, spec, initial.copy())
            if "table" not in result:
                return result
        name = result["table"]
        matches = [t for t in tables if t[0] == name]
        if len(matches) != 1:
            break
        _, fields, rows = matches[0]
        cursor = _cursor(tables, name)
        window = _window(tables, spec["window_table"], spec) if "window_table" in spec else None
        if i and (cursor is None or first_cursor is None or fields != columns or window != first_window
                  or cursor[0] != result.get("next_offset") or cursor[1:] != first_cursor[1:]):
            break
        if i == 0:
            columns, first_window, first_cursor = fields, window, cursor
        if cursor and len(rows) != min(cursor[2], cursor[1] - cursor[0]):
            # The rows are observations, but the cursor does not establish a safe continuation.
            break
        segments.append((matches[0], times[i]))
        if i:
            window_tables = [t for t in tables if t[0] == spec.get("window_table")]
            result = _evaluate_tables([matches[0], *window_tables], spec, initial.copy(), segments=segments)
            result["page_received_at"] = times[:i + 1]
        result["pages_checked"] = i + 1
        if cursor and cursor[0] + cursor[2] < cursor[1]:
            result["next_offset"] = cursor[0] + cursor[2]
            if result["missing"]:
                result["reason"] += " Источник сообщает о следующей странице."
    else:
        return result
    result.pop("next_offset", None)
    if len(pages) > 1 or "table" in result:
        result["pagination_error"] = True
        result["reason"] += " Продолжение выдачи не подтверждено."
    return result


def _evaluate_tables(tables, spec, result, *, segments=None):
    now = result["checked_at"]
    result["observations"] = observations = {}
    result["source_times"] = source_times = {}
    result["rejected"] = rejected = {}
    result["violated"] = violated = []
    start, end = spec.get("start_at", 0), spec.get("end_at", math.inf)
    if window_name := spec.get("window_table"):
        interval = _window(tables, window_name, spec)
        if not interval:
            result["reason"] = "Источник не подтвердил единственное окно наблюдения для этого режима."
            return result
        result["window"] = {"table": window_name, "start": interval[0], "end": interval[1]}
        start, end = max(start, interval[0]), min(end, interval[1])
        if start >= end:
            result["reason"] = "Окно источника не пересекает запрошенный период."
            return result
        if now < start:
            return {**result, "status": "deferred", "resume_at": start, "expires_at": end,
                    "reason": "Источник указал предстоящее окно наблюдения."}
        if now >= end:
            result["reason"] = "Подтверждённое окно наблюдения закончилось."
            return result
        if not spec.get("time_field"):
            result["reason"] = "Для измерения в этом окне требуется время обновления строки."
            return result

    required = {spec["key_field"], *spec["value_fields"]}
    required.update(spec[f] for f in ("time_field", "mode_field") if f in spec)
    matches = [t for t in tables if (not spec.get("table") or t[0] == spec["table"])
               and isinstance(t[1], list) and all(isinstance(c, str) for c in t[1])
               and len(t[1]) == len(set(t[1])) and required.issubset(t[1])]
    if len(matches) != 1:
        result["error"] = "invalid_schema"
        result["reason"] = "Нужно уточнить схему: ожидаемые имена полей должны указывать на одну таблицу."
        result["available_schema"] = [
            {"table": _name(name), "columns": [label for col in columns[:32] if (label := _name(col))]}
            for name, columns, _ in tables[:study_dataset.MAX_TABLES] if isinstance(columns, list)
        ]
        return result
    table = matches[0]
    result["table"] = table[0]
    result["source_fields"] = sorted(required)

    wanted = set(spec["keys"])
    # First choose the latest in-scope row per key, even if its value is empty.
    # Otherwise an older quote could silently replace a newer missing one.
    candidates = {}
    if segments is None:
        segments = [(table, result["received_at"])]
    for row, receipt in ((r, t) for segment, t in segments for r in _rows(segment)):
        k = row[spec["key_field"]]
        if type(k) not in (str, int) or (key := str(k).strip()) not in wanted:
            continue
        if "mode_field" in spec and row[spec["mode_field"]] != spec["mode_value"]:
            rejected.setdefault(key, "другой режим")
            continue
        ts = 0
        if "time_field" in spec:
            ts = _timestamp(row[spec["time_field"]])
            latest_possible = receipt if receipt is not None else now
            if (ts is None or ts > latest_possible or not start <= ts < end
                    or now - ts > spec.get("max_age_seconds", math.inf)):
                rejected.setdefault(key, "нет подходящего времени обновления")
                continue
        previous = candidates.get(key)
        value = _observation(row, spec)
        if previous is None or ts > previous[0]:
            candidates[key] = ts, value
        elif ts == previous[0] and value != previous[1]:
            candidates[key] = ts, None
    for key in spec["keys"]:
        if key not in candidates:
            continue
        stamp, value = candidates[key]
        if "time_field" in spec:
            source_times[key] = stamp
        if value is None:
            rejected[key] = "значения отсутствуют, противоречивы или непригодны для операции"
            continue
        if "expect" in spec:
            accepted = _accept(value, spec["expect"])
            if accepted is None:
                rejected[key] = "тип значения не позволяет проверить критерий"
                continue
            if not accepted:
                violated.append(key)
        observations[key] = value
        rejected.pop(key, None)
    missing = result["missing"] = [key for key in spec["keys"] if key not in observations]
    if violated:
        result.update(status="failed", reason="Наблюдаемые значения опровергли заданный критерий.")
    elif missing:
        status = "partial" if observations else "blocked"
        reason = f"В полученном ответе подтверждено {len(observations)} из {len(wanted)}."
        result.update(status=status, reason=reason)
    else:
        result.update(status="passed", reason=f"Проверены значения для всех {len(wanted)} запрошенных ключей.")
    return result
