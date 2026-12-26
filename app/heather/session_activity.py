"""Bounded timeline shared by chat, autorun and Study."""

from __future__ import annotations

import json
import re

from . import inline_img

FILTERED_AT_KEY = "session_filtered_at"
OWNER_INPUT_KEY = "session_program_owner_messages"
FILTERED_MID_KEY = "session_filtered_message_id"
REJECTED_IDS_KEY = "session_rejected_ids"
RECOVERY_IDS_KEY = "session_recovery_ids"


def rejected_ids(store) -> set[int]:
    return set(store.get(REJECTED_IDS_KEY) or [])


def dialogue(store, before_id=None, limit=30):
    """Apply the chat filter before LIMIT so background logs cannot displace a real exchange."""
    edge = float(store.get(FILTERED_AT_KEY) or 0)
    keep = set(store.get(RECOVERY_IDS_KEY) or [])
    rejected = rejected_ids(store)
    # У новой реплики время может быть раньше границы (очередь, сон, коррекция часов).
    boundary = store.get(FILTERED_MID_KEY)
    return [m for m in store.messages(before_id=before_id, limit=limit + min(len(rejected), 120), dialogue=True)
            if m["id"] not in rejected and (m["id"] in keep or
                (m["id"] > boundary if boundary is not None else m["ts"] > edge))][-limit:]


def reset_filtered_session(store, mid, now):
    rows = dialogue(store, before_id=mid, limit=60)
    while rows and rows[-1]["role"] != "heather":
        rows.pop()
    last = store.messages(limit=1)
    changes = {FILTERED_MID_KEY: mid if mid is not None else (last[-1]["id"] if last else 0),
               RECOVERY_IDS_KEY: [m["id"] for m in rows[-30:]], FILTERED_AT_KEY: now,
               "session_id": None, "session_ctx": 0}
    if mid is not None:
        changes[REJECTED_IDS_KEY] = sorted(rejected_ids(store) | {mid})
    store.set_many(changes)


_IMAGE_REFERENCE = re.compile(
    r"!\[[^\]\n]*\]\([^\n)]*\)|data:image/[^\s]+|\[вложение:[^\]\n]*\]|"
    r"(?<![^\s\[\]()<>])[^\s\[\]()<>]+\.(?:jpe?g|png|webp|gif|bmp|avif|heic)"
    r"(?:[?#][^\s]*)?(?!\w)", re.I)


def text_only(text: str, attachments: list[dict]) -> str:
    """Carry conversation across a provider rejection without attachment references."""
    text = inline_img.strip(text)
    for att in attachments:
        if not isinstance(att, dict):
            continue
        for key in ("path", "name"):
            value = att.get(key)
            if isinstance(value, str) and value:
                text = text.replace(value, "")
    return _IMAGE_REFERENCE.sub("", text).strip()


def recent(core, *, since: float = 0, only_new_auto: bool = False, omit_owner_ids=()) -> list[dict]:
    rows = []
    owner_input = set(core.store.get(OWNER_INPUT_KEY, [])) if only_new_auto else set()
    rejected = rejected_ids(core.store)
    if hasattr(core.store, "work"):
        rejected.update(core.store.work.deferred_ids())
    for item in core.store.messages(limit=14):
        if item["id"] in rejected or item["ts"] <= since or item["role"] not in ("user", "heather"):
            continue
        source = item.get("source", "chat")
        if item["role"] == "user" and item["id"] in omit_owner_ids:
            continue
        if only_new_auto and source not in ("auto", "image_delivery") and item["id"] not in owner_input:
            continue
        text = (text_only(item["text"], item.get("attachments") or [])
                if source == "image_delivery" else item["text"])
        rows.append({"ts": item["ts"], "kind": source, "role": item["role"],
                     "text": text[:650]})
    for item in getattr(core.autorun, "actions", ())[-12:]:
        if item["ts"] > since:
            rows.append({"ts": item["ts"], "kind": "action", "text": item["text"][:225],
                         "ok": item["ok"], "note": item["note"][:140]})
    return sorted(rows, key=lambda row: row["ts"])


def for_chat(core) -> tuple[str, float]:
    after = max(float(core.store.get("session_activity_at") or 0),
                float(core.store.get(FILTERED_AT_KEY) or 0))
    rows = recent(core, since=after, only_new_auto=True)
    if not rows:
        return "", after
    return ("[от программы — журнал работы и сообщения этой переписки. "
            "Используй их как контекст текущего запроса.]\n"
            + json.dumps(rows, ensure_ascii=False) + "\n[конец журнала переписки]\n\n", rows[-1]["ts"])
