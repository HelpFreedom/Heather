"""Inspect public tables without a model call for each row or column."""

from __future__ import annotations

import csv
import io
import json
import re
from collections import Counter
from datetime import date

MAX_TABLES = 8
MAX_SAMPLE = 12
MAX_BYTES = 2_000_000
MAX_ROWS = 50_000
MAX_CELLS = 500_000


class DatasetLimit(ValueError):
    """The response would exceed the local parser's memory or row budget."""


def _json_tables(document):
    blocks = (("", document),)
    if isinstance(document, dict) and not (isinstance(document.get("columns"), list)
                                           and isinstance(document.get("data"), list)):
        blocks = document.items()
    rows_left, cells_left = MAX_ROWS, MAX_CELLS
    for name, block in blocks:
        if isinstance(block, dict) and isinstance(block.get("columns"), list) and isinstance(block.get("data"), list):
            columns, rows = block["columns"], block["data"]
            count = len(rows)
            cells = len(columns) + sum(len(r) for r in rows if isinstance(r, list))
        elif isinstance(block, list) and any(isinstance(r, dict) for r in block):
            count = len(block)
            if count > rows_left:
                raise DatasetLimit()
            # The producer may give every object a different set of keys. Check the
            # size of the dense projection before allocating any of its rows.
            names = {}
            for row in block:
                if isinstance(row, dict):
                    for label in row:
                        names[label] = None
                        if len(names) == 128:
                            break
                if len(names) == 128:
                    break
            columns = list(names)
            cells = len(columns) * (count + 1)
            if cells > cells_left:
                raise DatasetLimit()
            rows = [[row.get(label) for label in columns] for row in block if isinstance(row, dict)]
        else:
            continue
        rows_left -= count
        cells_left -= cells
        if rows_left < 0 or cells_left < 0:
            raise DatasetLimit()
        yield name, columns, rows


def tables(content: bytes) -> list:
    if len(content) > MAX_BYTES:
        raise DatasetLimit()
    text = content.decode("utf-8-sig")
    if text.lstrip().startswith(("{", "[")):
        return list(_json_tables(json.loads(text)))
    first_line = text.split("\n", 1)[0]
    if len(first_line) > 8192:
        raise DatasetLimit()
    dialect = csv.Sniffer().sniff(first_line, delimiters=",;\t")
    reader = csv.reader(io.StringIO(text), dialect, doublequote=True, strict=True)
    columns = next(reader, [])
    if len(columns) < 2:
        return []
    rows = []
    cells = len(columns)
    for row in reader:
        cells += len(row)
        if len(rows) >= MAX_ROWS or cells > MAX_CELLS:
            raise DatasetLimit()
        rows.append(row)
    return [("", columns, rows)]


def inspect(content: bytes, *, keys=(), fields=(), years=()) -> dict:
    try:
        inputs = tables(content)
    except DatasetLimit:
        return {"status": "unsupported_table", "reason": "Таблица слишком велика. Нужна меньшая страница выгрузки."}
    except (UnicodeError, ValueError, csv.Error, RecursionError):
        return {"status": "unsupported_table"}
    wanted = tuple(dict.fromkeys(str(key).strip().casefold() for key in keys if key))[:50]
    fields = tuple(dict.fromkeys(field.casefold() for field in fields))[:24]
    reports = []
    for name, columns, raw_rows in inputs[:MAX_TABLES]:
        if not columns or not all(isinstance(col, str) for col in columns):
            continue
        rows = [row for row in raw_rows if isinstance(row, list) and len(row) == len(columns)]
        symbols = set(wanted)
        hits = Counter(i for row in rows for i, value in enumerate(row)
                       if isinstance(value, (str, int)) and str(value).strip().casefold() in symbols)
        key_index = max(hits, key=hits.get) if hits else None
        selected = [row for row in rows if key_index is not None and str(row[key_index]).strip().casefold() in symbols]
        found = {str(row[key_index]).strip().casefold() for row in selected}
        by_key = {str(row[key_index]).strip().casefold(): row for row in reversed(selected)}
        samples = [by_key[key] for key in wanted if key in by_key] if wanted else rows[:MAX_SAMPLE]
        dated = {}
        for i, column in enumerate(columns):
            if not re.search(r"date|time|дата|время|period|период", column, re.I):
                continue
            days = []
            for row in selected if wanted else rows:
                try:
                    days.append(date.fromisoformat(str(row[i])[:10]).isoformat())
                except ValueError:
                    continue
            if days:
                dated[column] = {"first": min(days), "last": max(days), "years": sorted({day[:4] for day in days})}
        missing_fields = sorted(set(fields) - {col.casefold() for col in columns})
        observed_years = {year for value in dated.values() for year in value["years"]}
        shown_columns = [i for i, col in enumerate(columns)
                         if i == key_index or col.casefold() in fields or col in dated]
        shown_columns = (shown_columns or list(range(len(columns))))[:12]
        reports.append({"table": name, "rows": len(rows), "columns": columns[:60],
                        "key_column": columns[key_index] if key_index is not None else "",
                        "found": [key for key in wanted if key in found],
                        "missing_from_response": [key for key in wanted if key not in found],
                        "missing_fields": missing_fields, "date_ranges": dated,
                        "unobserved_years": sorted(set(years) - observed_years),
                        "sample_columns": [columns[i] for i in shown_columns],
                        "samples": [[str(row[i])[:100] if row[i] is not None else None for i in shown_columns]
                                    for row in samples[:MAX_SAMPLE]]})
    if not reports:
        return {"status": "unsupported_table"}
    reports.sort(key=lambda report: (-len(report["found"]), len(report["missing_fields"]), -report["rows"]))
    return {"status": "ok", "tables": reports}
