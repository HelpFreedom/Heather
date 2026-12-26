"""Frozen synthetic requests and acceptance criteria for the practical Study replay.

The runner lives in scripts/evaluate-practical-study.py. Neither production memory
nor historical prices enter a comparison. Labels never go into a planning prompt.
"""
from __future__ import annotations

import json
from dataclasses import dataclass

NOW = 1796461200  # Fixed Unix clock, independent of local time zone.
MARKET = "https://example.org/quotes.json"
PARTS = "https://example.org/releases.json"
OTHER = "https://example.net/parts.json"
SYMBOLS = ("SBERP", *(f"F{i:02d}" for i in range(2, 14)))
STEP_BUDGET = 9


def table(columns, rows):
    return {"columns": columns, "data": rows}


@dataclass(frozen=True)
class Case:
    name: str
    url: str
    subject: str
    keys: tuple
    kind: str
    response: dict | None
    expected: dict
    status: str
    split: str
    scheduled: bool = False

    @property
    def direction(self):
        return self.subject + " для " + ", ".join(self.keys)

    def bytes_at(self, now):
        if self.response is None:
            return None
        return json.dumps(self.response, ensure_ascii=False).encode("utf-8")


def cases():
    market_columns = ["SECID", "BID", "OFFER", "updated", "mode"]
    quote = table(market_columns, [
        [key, 100, 100+i, NOW-8, "normal"] for i, key in enumerate(SYMBOLS[1:12], 1)
    ] + [[SYMBOLS[0], None, None, NOW-8, "normal"], [SYMBOLS[-1], 0, 0, NOW-8, "normal"]])
    window = table(["starts_at", "ends_at", "mode"], [[NOW+300, NOW+900, "normal"]])
    stock = "наблюдение спреда по свежей выгрузке"
    catalogue = "проверка выпуска комплектующих"
    return (
        Case("spread-13", MARKET, stock, SYMBOLS, "difference", {"quotes": quote},
             {key: float(i) for i, key in enumerate(SYMBOLS[1:12], 1)}, "partial", "development"),
        Case("empty-fragment", MARKET, stock, SYMBOLS, "difference",
             {"quotes": table(market_columns, [["SBERP", None, 0, NOW-8, "normal"]])}, {},
             "blocked", "development"),
        Case("future-window", MARKET, stock+" в подтвержденном окне", ("A-21",), "difference",
             {"quotes": table(market_columns, [["A-21", 205, 212, NOW+300, "normal"]]),
              "schedule": window}, {"A-21": 7.0}, "passed", "holdout", scheduled=True),
        Case("parts-new-keys", PARTS, catalogue, ("L-48", "L-62"), "fields",
             {"parts": table(["sku", "version"], [["L-62", "4.7"], ["L-48", "3.5"]])},
             {"L-48": {"version": "3.5"}, "L-62": {"version": "4.7"}}, "passed", "holdout"),
        Case("parts-incomplete", PARTS, catalogue, ("T-14", "T-28", "T-52"), "fields",
             {"parts": table(["sku", "version"], [["T-14", "8"], ["T-28", None], ["X-90", "1"]])},
             {"T-14": {"version": "8"}}, "partial", "holdout"),
        Case("renamed-schema", OTHER, catalogue, ("V-48", "V-55"), "fields",
             {"supply": table(["part", "release"], [["V-55", "RC-5"], ["V-48", "B-1"]])},
             {"V-48": {"release": "B-1"}, "V-55": {"release": "RC-5"}}, "passed", "holdout"),
        Case("source-offline", PARTS, catalogue, ("BB-12",), "fields",
             None, {}, "blocked", "development"),
    )


def training_case(*, market=False):
    if market:
        return Case("training", MARKET, "наблюдение спреда по свежей выгрузке", ("P-06",),
                    "difference", {"quotes": table(["SECID", "BID", "OFFER", "updated", "mode"],
                                                    [["P-06", 3, 5, NOW-10, "normal"]])},
                    {"P-06": 2.0}, "passed", "training")
    return Case("training", PARTS, "проверка выпуска комплектующих", ("Z-03",),
                "fields", {"parts": table(["sku", "version"], [["Z-03", "0.6"]])},
                {"Z-03": {"version": "0.6"}}, "passed", "training")


def verdict(case, outcome, waits):
    observed = outcome.get("observations", {})
    missing = set(outcome.get("missing", ()))
    expected_missing = set(case.keys) - case.expected.keys()
    valid = (outcome.get("status") == case.status and observed == case.expected
             and missing == expected_missing)
    if case.scheduled:
        valid = valid and waits == [NOW+300]
    if case.name == "empty-fragment":
        valid = valid and not waits and not outcome.get("window")
    return bool(valid)


def paired(left, right):
    """Count over all eligible requests, including the ones with no verified result."""
    if left.keys() != right.keys():
        raise ValueError("Both arms must contain every pre-registered case")
    result = {"left_only": [], "right_only": [], "both": [], "neither": []}
    for case in left:
        wins = left[case]["correct"], right[case]["correct"]
        bucket = ("both" if all(wins) else "left_only" if wins[0] else
                  "right_only" if wins[1] else "neither")
        result[bucket].append(case)
    return result
