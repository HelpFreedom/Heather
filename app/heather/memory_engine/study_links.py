"""Поиск межтиповых связей уроков по локальному индексу."""

import hashlib
import re
import time
from urllib.parse import urlsplit

from .knowledge import edge, public_lesson_source
from .repository import digest
from .search import Query, applicability, dense_rank, standout, words

STATE = "mem2_study_context_checks"
KINDS = ("note", "diary", "chat")
RECHECK_SECONDS = 15 * 60


def source_reference(lesson):
    public_source = public_lesson_source(lesson.source)
    if not public_source:
        return None
    url = urlsplit(public_source)
    if url.path in ("", "/") and not url.query:
        return None
    return re.compile(r"(?<![\w./?&=#@%:+~-])" + re.escape(public_source) + r"(?=$|[\s)\]}>»’\"'.,;])")


def reference_edge(lesson, record, reference) -> dict | None:
    if not reference.search(record.text):
        return None
    quote = " ".join(lesson.source_evidence.split())
    if lesson.status == "verified" and len(quote) >= 45 and len(set(words(quote))) >= 7:
        text = " ".join(record.text.split())
        distance = len(quote) + 160
        for match in reference.finditer(text):
            before = text[max(0, match.start() - distance):match.start()]
            after = text[match.end():match.end() + distance]
            if quote in before or quote in after:
                return edge(lesson, record, "related_to", "study_context", "verified",
                            "В записи и уроке совпадают публичный источник и проверенная дословная выдержка",
                            "shared_excerpt")
    return edge(lesson, record, "related_to", "study_context", "candidate",
                "В записи указана та же публичная ссылка, что и в уроке", "reference")


def current_reference(lesson, record) -> dict | None:
    reference = source_reference(lesson)
    query = Query(lesson.title, lesson.attributes, historical=False, complex=False)
    if lesson.status == "archived" or not reference or applicability(query, record)[0] in ("excluded", "mismatch"):
        return None
    return reference_edge(lesson, record, reference)


def candidates(lesson, records, lexicon, representations, groups) -> list[dict]:
    query = Query(lesson.title, lesson.attributes, historical=False, complex=False)
    tokens = {lexicon.normalized[word]: word for word in words(lesson.passage()) if word in lexicon.normalized}
    rare = {word for word in tokens if len(word) >= 4 and not word.isdecimal()
            and len(lexicon.postings[word]) <= max(8, len(records) // 10)}
    reference = source_reference(lesson)
    found = []
    for kind in KINDS:
        scope = {key for key in groups[kind] if applicability(query, records[key])[0] not in ("excluded", "mismatch")}
        ranked = {}
        for model, vectors in representations.items():
            scores = dense_rank(vectors.get(lesson.id), vectors, scope)
            for key in standout(scores, 3.1):
                ranked.setdefault(key, []).append(model)
        matches = set(ranked)
        exact = {key: proof for key in scope if reference and (proof := reference_edge(lesson, records[key], reference))}
        matches.update(exact)
        eligible = []
        for key in matches:
            anchors = rare.intersection(lexicon.by_record[key])
            entities = lesson.attributes.entities & records[key].attributes.entities
            if key not in exact and len(anchors) < 2 and not (entities and anchors):
                continue
            models = ranked.get(key, ())
            proof_rank = 2 if key not in exact else int(exact[key]["status"] != "verified")
            eligible.append((proof_rank, -len(models), -len(anchors), key, anchors))
        if not eligible:
            continue
        _, _, _, key, anchors = min(eligible, key=lambda item: item[:4])
        if key in exact:
            found.append(exact[key])
            continue
        common = sorted(anchors, key=lambda word: (len(lexicon.postings[word]), word))[:3]
        models = "/".join(model.upper() for model in sorted(ranked[key]))
        reason = f"Смысловое совпадение по {models}. Общие термины: " + ", ".join(tokens[word] for word in common)
        found.append(edge(lesson, records[key], "related_to", "study_context", "candidate", reason, "semantic"))
    return found


def maintain(repo, records, lexicon, representations, *, maximum=3, seconds=.8) -> int:
    now = time.time()
    limit = time.monotonic() + seconds
    saved = repo.store.get(STATE, {})
    lessons = {key: record for key, record in records.items() if record.kind == "lesson" and record.status != "archived"}
    checked = {key: value for key, value in saved.items() if key in lessons}
    pending = []
    for key, lesson in lessons.items():
        models = sorted(model for model, vectors in representations.items() if key in vectors)
        if not models and not source_reference(lesson):
            continue
        provenance = "\0".join((lesson.source, lesson.source_evidence, lesson.status))
        stamp = [digest(lesson), hashlib.sha256(provenance.encode()).hexdigest(), models]
        previous = checked.get(key) or {}
        changed = stamp != previous.get("stamp")
        if changed or previous.get("time", 0) + RECHECK_SECONDS <= now:
            pending.append((not changed, previous.get("time", 0), -lesson.received, key, stamp))
    groups = {kind: {key for key, record in records.items() if record.kind == kind} for kind in KINDS}
    done = 0
    for _, _, _, key, stamp in sorted(pending)[:maximum]:
        if done and time.monotonic() >= limit:
            break
        lesson = lessons[key]
        found = candidates(lesson, records, lexicon, representations, groups)
        if repo.replace_study_context_edges(lesson, found):
            checked[key] = {"stamp": stamp, "time": now}
            done += 1
    if checked != saved:
        repo.store.set(STATE, checked)
    return done
