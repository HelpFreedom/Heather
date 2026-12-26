"""Описание эффектов модулей. Декларация не меняет права и не запускает повторов."""
from __future__ import annotations

import re

_NAME = re.compile(r"[a-zA-Z][a-zA-Z0-9_-]{0,63}")
_FIELDS = {"action", "effect", "confirm", "retry", "status", "cancel", "events", "reversible"}


def valid(name, spec):
    if not isinstance(name, str) or not _NAME.fullmatch(name) or not isinstance(spec, dict):
        return False
    events = spec.get("events", [])
    return (not spec.keys() - _FIELDS
            and isinstance(spec.get("action"), str) and _NAME.fullmatch(spec["action"])
            and spec.get("effect") in ("read", "local", "external", "paid")
            and spec.get("confirm") in ("result", "image", "accepted")
            and spec.get("retry") in ("never", "read", "status")
            and (spec["retry"] != "read" or spec["effect"] == "read")
            and (spec["retry"] != "status" or "status" in spec)
            and isinstance(spec.get("reversible", False), bool)
            and isinstance(events, list) and len(events) <= 32
            and all(isinstance(key, str) and _NAME.fullmatch(key)
                    for key in events + [spec[k] for k in ("status", "cancel") if k in spec]))


def errors(manifest):
    specs = manifest.get("operations", {})
    if not isinstance(specs, dict) or len(specs) > 256 or (specs and not manifest.get("tools")):
        return ["operations требует словарь операций и команду tools"]
    return [f"Некорректное описание операции {str(key)[:64]}" for key, spec in specs.items()
            if not valid(key, spec)]


def catalog(installed):
    result = {}
    for row in installed:
        if not row.get("enabled") or row.get("error"):
            continue
        m = row["manifest"]
        if errors(m):
            continue
        prefix = "mcp__mod_" + row["name"].replace("-", "_") + "__"
        result.update({prefix + key: spec for key, spec in m.get("operations", {}).items()})
    return result
