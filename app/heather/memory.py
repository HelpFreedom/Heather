"""Индекс памяти Хизер и данные для карты. Тексты остаются в своих источниках."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import re
import sys
import time
from array import array
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import NamedTuple

from . import config, meaning, recall, session_activity
from .memory_terms import russian_stems
from .voice import display_text

log = logging.getLogger("heather.memory")
MODEL_VERSION = "multilingual-e5-small-6a0d452"
DIMENSIONS = 384
BATCH = 12
SCAN_SEC = 120
COSINE_MIN = .80
GRAPH_MIN = .86
GRAPH_VECTOR_PREFIX = "similar:"
REVIEWABLE_LINKS = {"semantic", "related", "conflict"}
GRAPH_STOP = recall.STOP | {"только", "можно", "нужно", "будет", "после", "перед", "какой",
                            "проверить", "проверка", "использовать", "основной", "источник",
                            "хизер", "хозяина", "сначала", "дальше", "например", "через", "две",
                            "система", "тема", "месяц", "мес", "отрезок", "данные", "запись",
                            "the", "and", "for", "from", "with", "this", "that", "about"}
KINDS = {"note": "Память", "diary": "Дневник", "chat": "Переписка",
         "lesson": "Уроки", "meta": "Метаобучение"}


class Entry(NamedTuple):
    id: str
    kind: str
    title: str
    text: str
    origin: str
    group: str
    ts: float

    def passage(self) -> str:
        return f"{self.title}\n{self.text}"

    def fingerprint(self) -> str:
        return hashlib.sha256((MODEL_VERSION + "\0" + self.passage()).encode()).hexdigest()

    def node(self) -> dict:
        return {"id": self.id, "kind": self.kind, "title": self.title, "text": self.text[:200],
                "origin": self.origin, "group": self.group, "ts": self.ts}


def short(value: str, limit: int) -> str:
    return " ".join(str(value or "").split())[:limit]


def cosine(left, right) -> float:
    return sum(a * b for a, b in zip(left, right))


def semantic_version(first: Entry, second: Entry) -> str:
    return first.fingerprint() + second.fingerprint()


def semantic_links(entries: dict[str, Entry], vectors: dict, existing: set) -> list[dict]:
    """Keep reciprocal neighbours with specific shared terms or very close content."""
    tokens = {}
    for key in vectors:
        words = re.findall(r"\b[^\W\d_][^\W_]{2,}\b", entries[key].passage().casefold().replace("ё", "е"))
        tokens[key] = sorted(set(words) - GRAPH_STOP)
    stems = russian_stems({word for words in tokens.values() for word in words} | GRAPH_STOP)
    stop = {stems[word] for word in GRAPH_STOP}
    terms = {key: {stems[word]: word for word in words if stems[word] not in stop}
             for key, words in tokens.items()}
    frequency = Counter(term for words in terms.values() for term in words)
    ranked = {key: [] for key in vectors}
    keys = sorted(vectors)
    for i, first in enumerate(keys):
        origin = entries[first].origin
        for second in keys[i + 1:]:
            if (frozenset((first, second)) in existing
                    or (entries[first].kind in ("note", "diary") and origin == entries[second].origin)):
                continue
            score = cosine(vectors[first], vectors[second])
            if score >= GRAPH_MIN:
                ranked[first].append((score, second))
                ranked[second].append((score, first))
    closest = {key: {other: score for score, other in sorted(pair, reverse=True)[:3]}
               for key, pair in ranked.items()}
    result = []
    for first, neighbours in closest.items():
        for second, score in neighbours.items():
            if first >= second or first not in closest[second]:
                continue
            anchors = sorted(terms[first].keys() & terms[second].keys(),
                             key=lambda term: (frequency[term], -len(term), term))
            anchors = [terms[first][a] for a in anchors if frequency[a] <= max(4, len(keys) * .10)]
            # Especially close paraphrases can use different words. Require both lists
            # to agree on the best match and give it a lead over the alternatives.
            clear = all(next(iter(closest[key])) == other
                        and score - max((s for cid, s in closest[key].items() if cid != other),
                                        default=GRAPH_MIN) >= .025
                        for key, other in ((first, second), (second, first)))
            if len(anchors) < 2 and not (clear and score >= (.91 if anchors else .94)):
                continue
            result.append({"from": first, "to": second, "kind": "semantic",
                           "note": ("Общие термины · " + ", ".join(anchors[:4]) if anchors
                                    else "Взаимно ближайшие записи по смыслу"),
                           "version": semantic_version(entries[first], entries[second])})
    return result


class Encoder:
    def __init__(self):
        root = config.HOME / "state" / "memory-model"
        self.root = Path(os.environ.get("HEATHER_MEMORY_MODEL") or root).expanduser()
        existing = Path.home() / ".local" / "share" / "heather" / "speech" / ".venv" / "bin" / "python"
        self.python = os.environ.get("HEATHER_MEMORY_PYTHON") or (
            str(existing) if existing.is_file() else sys.executable)
        self.proc: asyncio.subprocess.Process | None = None
        self.lock = asyncio.Lock()
        self.retry_at = 0.0

    def installed(self) -> bool:
        return (self.root / "model_qint8_avx512_vnni.onnx").is_file() and (
            self.root / "tokenizer.json").is_file()

    async def encode(self, texts: list[str], *, query: bool = False) -> list[array]:
        if not texts or not self.installed() or time.monotonic() < self.retry_at:
            return []
        async with self.lock:
            try:
                if self.proc is None or self.proc.returncode is not None:
                    self.proc = await asyncio.create_subprocess_exec(
                        self.python, "-I", str(Path(__file__).with_name("memory_embed.py")),
                        str(self.root), stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.DEVNULL, env={"PATH": os.defpath,
                                                               "HF_HUB_OFFLINE": "1"},
                        limit=512 * 1024)
                proc = self.proc
                proc.stdin.write((json.dumps({"texts": texts, "query": query}, ensure_ascii=False)
                                  + "\n").encode())
                await proc.stdin.drain()
                response = json.loads(await asyncio.wait_for(proc.stdout.readline(), 18))
                vectors = [array("f", v) for v in response["vectors"]]
                if len(vectors) != len(texts) or any(
                        len(v) != DIMENSIONS or not all(math.isfinite(f) for f in v) for v in vectors):
                    raise ValueError("embeddings")
                return vectors
            except asyncio.CancelledError:
                await self.close()
                raise
            except (OSError, RuntimeError, ValueError, KeyError, TypeError, asyncio.TimeoutError):
                self.retry_at = time.monotonic() + SCAN_SEC
                await self.close()
                log.warning("локальный индекс: кодировщик недоступен, работает поиск по словам")
                return []

    async def close(self) -> None:
        proc, self.proc = self.proc, None
        if proc is not None:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
            await proc.wait()


def file_entries(path: Path, folder: Path, kind: str) -> list[Entry]:
    try:
        if path.is_symlink():
            return []
        with path.open(encoding="utf-8") as f:
            raw = f.read(140_000)
        ts = path.stat().st_mtime
    except (OSError, UnicodeError):
        return []
    try:
        name = str(path.relative_to(config.HOME))
    except ValueError:
        name = f"{folder.name}/{path.relative_to(folder)}"
    title = path.stem
    if kind == "diary":
        try:
            ts = datetime.fromisoformat(title).timestamp()
        except ValueError:
            pass
    text = []
    result = []

    def flush() -> None:
        if not text:
            return
        number = len(result)
        result.append(Entry(f"file:{name}:{number}", kind, title[:170],
                            "\n".join(text), name, path.stem, ts))
        text.clear()

    for part in re.split(r"\n{2,}|\n(?=#+\s)", raw):
        part = part.strip()
        if part.startswith("#"):
            heading, _, part = part.partition("\n")
            flush()
            title = heading.lstrip("# ").strip() or path.stem
        if len(part) < 35:
            continue
        if sum(map(len, text)) + len(part) > 1350:
            flush()
        while len(part) > 1350:
            cut = part.rfind(" ", 800, 1350)
            cut = cut if cut > 0 else 1350
            text.append(part[:cut])
            flush()
            part = part[cut:].strip()
        if part:
            text.append(part)
    flush()
    return result


class Memory:
    def __init__(self, core, encoder=None):
        self.core = core
        self.store = core.store
        self.encoder = encoder or Encoder()
        self.intent_templates = {}
        self.entries: dict[str, Entry] = {}
        self.vectors: dict[str, array] = {}
        self.similarity_vectors: dict[str, array] = {}
        self.fingerprints: dict[str, str] = {}
        self.task: asyncio.Task | None = None
        self.epoch = 0
        self.next_scan = 0.0
        self.graph_cache = None

    def dirty(self) -> None:
        self.next_scan = 0.0
        self.graph_cache = None

    def forget(self, since: float, until: float) -> None:
        self.epoch += 1
        for key in [k for k, e in self.entries.items()
                    if e.kind == "chat" and since <= e.ts <= until]:
            self.entries.pop(key, None)
            self.vectors.pop(key, None)
            self.similarity_vectors.pop(key, None)
            self.fingerprints.pop(key, None)
        self.dirty()

    def _snapshot(self) -> dict[str, Entry]:
        entries = []
        for kind, folder in (("note", config.MEMORY), ("diary", config.DIARY)):
            paths = sorted(folder.glob("*.md"))
            paths += sorted((folder / "cold").glob("*.md")) if kind == "note" else []
            if kind == "diary":
                paths = paths[-75:]
            for path in paths:
                entries.extend(file_entries(path, folder, kind))
        for card in self.store.study_cards(800):
            body = "\n".join(str(card[k]) for k in
                             ("finding", "method", "practice", "caveat") if card.get(k))
            entries.append(Entry("lesson:" + card["id"], "lesson", card["question"], body,
                                 card.get("source") or "Самообучение",
                                 card.get("parent") or card["id"], card["finished"]))
        for msg in self.store.memory_messages(480):
            title = "Хозяин" if msg["role"] == "user" else "Хизер"
            day = datetime.fromtimestamp(msg["ts"]).strftime("%d.%m.%Y")
            entries.append(Entry(f"chat:{msg['id']}", "chat", short(msg["text"], 85),
                                 short(display_text(msg["text"]), 1300), f"{title} · {day}",
                                 day, msg["ts"]))
        for item in self.store.get("study_meta", [])[-20:]:
            entries.append(Entry("meta:" + str(item["ts"]), "meta", "Оценка методов",
                                 item["text"], "Самообучение", "Методы", item["ts"]))
        return {entry.id: entry for entry in entries}

    def tick(self) -> None:
        if time.monotonic() >= self.next_scan and (self.task is None or self.task.done()):
            self.next_scan = time.monotonic() + SCAN_SEC
            self.task = self.core.spawn(self.refresh())

    async def refresh(self) -> None:
        epoch = self.epoch
        items = await asyncio.to_thread(self._snapshot)
        cache = await asyncio.to_thread(self.store.memory_vectors)
        if epoch != self.epoch:
            return
        sigs = {key: e.fingerprint() for key, e in items.items()}
        self.entries, self.fingerprints = items, sigs
        self.graph_cache = None
        self.store.remove_memory_vectors(key for key in cache
                                         if key.removeprefix(GRAPH_VECTOR_PREFIX) not in items)
        for prefix, table in (("", self.vectors), (GRAPH_VECTOR_PREFIX, self.similarity_vectors)):
            table.clear()
            for key, fingerprint in sigs.items():
                cached = cache.get(prefix + key)
                if cached and cached[0] == fingerprint and len(cached[1]) == DIMENSIONS * array("f").itemsize:
                    table[key] = array("f", cached[1])
        if not self.intent_templates and isinstance(self.encoder, Encoder) and self.encoder.installed():
            self.intent_templates = await meaning.prepare(self.encoder)
        await self._encode_missing(items, sigs, epoch, "", self.vectors)
        await self._encode_missing(items, sigs, epoch, GRAPH_VECTOR_PREFIX, self.similarity_vectors)

    async def _encode_missing(self, items: dict, sigs: dict, epoch: int, prefix: str, table: dict) -> None:
        if epoch != self.epoch:
            return
        missing = sorted(set(items) - set(table),
                         key=lambda key: (items[key].kind == "chat", -items[key].ts, key))
        for start in range(0, len(missing), BATCH):
            keys = missing[start:start + BATCH]
            vectors = await self.encoder.encode([items[key].passage()[:1700] for key in keys],
                                                query=bool(prefix))
            if not vectors or epoch != self.epoch:
                break
            self.store.save_memory_vectors([(prefix + k, sigs[k], v.tobytes()) for k, v in zip(keys, vectors)])
            table.update(zip(keys, vectors))
            if prefix:
                self.graph_cache = None

    async def close(self) -> None:
        if self.task and not self.task.done():
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        await self.encoder.close()

    async def search(self, query: str, kinds: set[str], limit: int, *,
                     semantic: bool = True, semantic_floor: float = COSINE_MIN,
                     allowed_ids: set[str] | None = None) -> list[Entry]:
        text = short(query, 1000)
        if not text or not self.entries:
            return []
        vector = None
        if semantic and self.vectors:
            task = asyncio.create_task(self.encoder.encode([text], query=True))
            try:
                answer = await asyncio.wait_for(task, 2.0)
                vector = answer[0] if answer else None
            except asyncio.TimeoutError:
                pass
        stems = recall.stems(text.replace("-", " "))
        epoch = self.epoch
        excluded = {f"chat:{mid}" for mid in session_activity.rejected_ids(self.store)}
        items = tuple(e for e in self.entries.values() if e.id not in excluded)
        vectors = dict(self.vectors) if vector is not None else {}
        def rank():
            scores = []
            for e in items:
                if e.kind not in kinds or (allowed_ids is not None and e.id not in allowed_ids):
                    continue
                body = e.passage().casefold().replace("ё", "е")
                hits = sum(stem in body for stem in stems)
                by_word = hits / max(len(stems), 1)
                match = cosine(vector, vectors[e.id]) if e.id in vectors else 0
                if (hits >= min(2, len(stems)) and hits) or match >= semantic_floor:
                    scores.append((max(0, match - .70) * 3 + by_word * .42, e.ts, e))
            scores.sort(key=lambda row: (-row[0], -row[1]))
            return [e for _, _, e in scores[:limit]]
        found = await asyncio.to_thread(rank)
        return found if epoch == self.epoch else [e for e in found if e.id in self.entries]

    def lesson_neighbors(self, card_id: str, limit=5) -> list[str]:
        key = "lesson:" + card_id
        vector = self.vectors.get(key)
        if vector is None:
            return []
        found = [(cosine(vector, v), k) for k, v in self.vectors.items()
                 if k.startswith("lesson:") and k != key]
        return [k.removeprefix("lesson:") for score, k in sorted(found, reverse=True)[:limit]
                if score >= COSINE_MIN]

    async def graph(self, query: str = "", *, history: bool = False) -> dict:
        if not self.entries:
            self.tick()
            epoch = self.epoch
            entries = await asyncio.to_thread(self._snapshot)
            if epoch == self.epoch and not self.entries:
                self.entries = entries
        epoch = self.epoch
        entries = self.entries
        if not history:
            lessons = [key.removeprefix("lesson:") for key, entry in entries.items() if entry.kind == "lesson"]
            active = {"lesson:" + card["id"] for card in self.store.study_applicable(lessons)}
            entries = {key: entry for key, entry in entries.items() if entry.kind != "lesson" or key in active}
        matches = await self.search(query, set(KINDS), 22, allowed_ids=set(entries)) if query.strip() else []
        matched = [e.id for e in matches]
        if self.graph_cache is None or history:
            draw = []
            for kind, count in (("note", 100), ("diary", 50), ("chat", 55), ("lesson", 55), ("meta", 10)):
                selected = sorted((e for e in entries.values() if e.kind == kind),
                                  key=lambda e: (-e.ts, e.id))
                if kind in ("note", "diary"):
                    # A cross-section of documents keeps a single long manual from filling the map.
                    groups: dict[str, list[Entry]] = {}
                    for e in selected:
                        groups.setdefault(e.origin, []).append(e)
                    selected = [es[i] for i in range(max(map(len, groups.values()), default=0))
                                for es in groups.values() if len(es) > i]
                draw.extend(selected[:count])
            base = await self._graph(draw)
            if epoch == self.epoch and not history:
                self.graph_cache = base
        else:
            base = self.graph_cache
        present = {node["id"] for node in base["nodes"]}
        if any(key not in present for key in matched):
            draw = [self.entries[key] for key in present if key in self.entries]
            draw.extend(e for e in matches if e.id not in present)
            base = await self._graph(draw)
        if epoch != self.epoch:
            allowed = set(self.entries)
            base = {"nodes": [n for n in base["nodes"] if n["id"] in allowed],
                    "edges": [e for e in base["edges"] if e["from"] in allowed and e["to"] in allowed]}
            matched = [k for k in matched if k in allowed]
        return {**base, "edges": self._reviewed_edges(base), "matches": matched, "indexed": len(self.vectors),
                "total": len(self.entries), "query": query, "history": history}

    def review_link(self, first: str, second: str, kind: str, version: str, verdict) -> bool:
        first, second = sorted((first, second))
        if (kind not in REVIEWABLE_LINKS or verdict not in ("confirmed", "dismissed", None)
                or first == second or first not in self.entries or second not in self.entries):
            return False
        if kind == "semantic":
            if version != semantic_version(self.entries[first], self.entries[second]):
                return False
        elif not (first.startswith("lesson:") and second.startswith("lesson:")):
            return False
        changed = self.store.review_memory_link(first, second, kind, version, verdict)
        if changed:
            self.graph_cache = None
            self.epoch += 1
        return changed

    def _reviewed_edges(self, graph: dict) -> list[dict]:
        ids = {node["id"] for node in graph["nodes"]} & self.entries.keys()
        edges = {(*sorted((e["from"], e["to"])), e["kind"]): e for e in graph["edges"]}
        for review in self.store.memory_link_reviews():
            first, second, kind = review["first_id"], review["second_id"], review["kind"]
            if first not in ids or second not in ids:
                continue
            key = first, second, kind
            if kind == "semantic":
                version = semantic_version(self.entries[first], self.entries[second])
                if review["version"] != version:
                    continue
                edges.setdefault(key, {"from": first, "to": second, "kind": kind, "version": version})
            if key in edges:
                edges[key] = {**edges[key], "owner": review["verdict"]}
        return list(edges.values())

    def detail(self, key: str) -> dict | None:
        entry = self.entries.get(key)
        if entry is None:
            return None
        data = {**entry.node(), "text": entry.text}
        if entry.kind == "lesson":
            cid = key.removeprefix("lesson:")
            card = self.store.study_card(cid) or {}
            data["stats"] = self.store.study_usage(cid)
            data["study_status"] = ("заменена" if card.get("superseded_by") else
                                    "практический урок" if self.store.study_applicable([cid]) else
                                    "попытка или справочная запись")
            for field in ("confidence", "criterion", "finding", "method", "practice", "caveat",
                          "source", "source_date"):
                data[field] = card.get(field)
            if topic_id := card.get("topic_id"):
                topic = self.store.get("study_topic:" + topic_id, {})
                if topic.get("title"):
                    related = [self.entries[other] for claim in topic.get("claims", []) if claim != cid
                               and (other := "lesson:" + claim) in self.entries]
                    data["topic"] = {"title": short(topic["title"], 240),
                                     "claims": [{"id": item.id, "title": item.title} for item in related[:4]],
                                     "open": [short(gap["gap"], 180) for gap in topic.get("open_gaps", [])[:3] if gap.get("gap")]}
        return data

    async def _graph(self, draw: list[Entry]) -> dict:
        ids = {entry.id for entry in draw}
        vectors = {k: v for k, v in self.similarity_vectors.items() if k in ids}
        nodes = [entry.node() for entry in draw]
        edges = []
        groups: dict[tuple, str] = {}
        for entry in draw:
            if entry.kind != "lesson":
                home = groups.setdefault((entry.kind, entry.group), entry.id)
                if home != entry.id:
                    edges.append({"from": home, "to": entry.id, "kind": "group"})
                continue
            card = self.store.study_card(entry.id.removeprefix("lesson:")) or {}
            for key, kind in (("parent", "branch"), ("superseded_by", "correction")):
                target = f"lesson:{card.get(key)}"
                if target in ids:
                    edges.append({"from": entry.id, "to": target, "kind": kind})
        for rel in self.store.study_relations():
            left, right = "lesson:" + rel["first_id"], "lesson:" + rel["second_id"]
            if left in ids and right in ids:
                edges.append({"from": left, "to": right, "kind": rel["kind"], "note": rel["note"],
                              "check": rel["check_verdict"], "reason": rel["check_reason"]})
        known = {frozenset((e["from"], e["to"])) for e in edges}
        entries = {entry.id: entry for entry in draw}
        edges.extend(await asyncio.to_thread(semantic_links, entries, vectors, known))
        return {"nodes": nodes, "edges": edges}
