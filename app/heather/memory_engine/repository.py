"""Versioned derived data in the existing SQLite store."""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import sys
import time
from array import array
from contextlib import contextmanager
from dataclasses import asdict, dataclass

from .search import Policy, Record, tuned_policy
from ..memory import short
from ..voice import display_text

SCHEMA_VERSION = 1
PROFILE_KEY = "mem2_applied_policy"
EXPERIMENT_PROTOCOL = 1
EDGE_TYPES = frozenset({"related_to", "supports", "contradicts", "supersedes", "extends",
                        "applies_to", "derived_from", "requires"})
SCHEMA = (
    """CREATE TABLE IF NOT EXISTS mem2_schema(version INTEGER PRIMARY KEY)""",
    """CREATE TABLE IF NOT EXISTS mem2_records(
        id TEXT PRIMARY KEY, digest TEXT NOT NULL, kind TEXT NOT NULL, metadata TEXT NOT NULL,
        source_message INTEGER REFERENCES messages(id) ON DELETE CASCADE)""",
    """CREATE INDEX IF NOT EXISTS mem2_records_message ON mem2_records(source_message)""",
    """CREATE TRIGGER IF NOT EXISTS mem2_message_edit AFTER UPDATE OF text ON messages
        WHEN OLD.text <> NEW.text BEGIN DELETE FROM mem2_records WHERE source_message=OLD.id; END""",
    """CREATE TABLE IF NOT EXISTS mem2_vectors(
        record_id TEXT NOT NULL REFERENCES mem2_records(id) ON DELETE CASCADE,
        space TEXT NOT NULL, model TEXT NOT NULL, revision TEXT NOT NULL, format TEXT NOT NULL,
        dimension INTEGER NOT NULL, prep TEXT NOT NULL, mode TEXT NOT NULL,
        digest TEXT NOT NULL, indexed_at REAL NOT NULL, state TEXT NOT NULL CHECK(state='current'),
        vector BLOB NOT NULL, PRIMARY KEY(record_id,space,mode))""",
    """CREATE INDEX IF NOT EXISTS mem2_vectors_space ON mem2_vectors(space,mode)""",
    """CREATE TABLE IF NOT EXISTS mem2_jobs(
        record_id TEXT NOT NULL REFERENCES mem2_records(id) ON DELETE CASCADE,
        space TEXT NOT NULL, digest TEXT NOT NULL, queued REAL NOT NULL,
        attempts INTEGER NOT NULL DEFAULT 0, retry_at REAL NOT NULL DEFAULT 0,
        PRIMARY KEY(record_id,space))""",
    """CREATE TABLE IF NOT EXISTS mem2_edges(
        source_id TEXT NOT NULL REFERENCES mem2_records(id) ON DELETE CASCADE,
        target_id TEXT NOT NULL REFERENCES mem2_records(id) ON DELETE CASCADE,
        kind TEXT NOT NULL, origin TEXT NOT NULL, confidence TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('candidate','proposed','verified','dismissed')),
        evidence TEXT NOT NULL, source_digest TEXT NOT NULL, target_digest TEXT NOT NULL,
        created REAL NOT NULL, PRIMARY KEY(source_id,target_id,kind,origin),
        CHECK(source_id<>target_id))""",
    """CREATE INDEX IF NOT EXISTS mem2_edges_target ON mem2_edges(target_id)""",
    """CREATE TABLE IF NOT EXISTS mem2_summaries(
        id TEXT PRIMARY KEY, text TEXT NOT NULL, created REAL NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS mem2_summary_sources(
        summary_id TEXT NOT NULL REFERENCES mem2_summaries(id) ON DELETE CASCADE,
        record_id TEXT NOT NULL REFERENCES mem2_records(id) ON DELETE CASCADE,
        PRIMARY KEY(summary_id,record_id))""",
    """CREATE TRIGGER IF NOT EXISTS mem2_summary_purge AFTER DELETE ON mem2_records BEGIN
        DELETE FROM mem2_summaries WHERE id IN
        (SELECT summary_id FROM mem2_summary_sources WHERE record_id=old.id); END""",
    """CREATE TRIGGER IF NOT EXISTS mem2_summary_source_purge
        AFTER DELETE ON mem2_summary_sources BEGIN
        DELETE FROM mem2_summaries WHERE id=old.summary_id; END""",
    """CREATE TABLE IF NOT EXISTS mem2_runs(
        id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, metrics TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS mem2_proposals(
        id TEXT PRIMARY KEY, created REAL NOT NULL, status TEXT NOT NULL
        CHECK(status IN ('pending','approved','rejected')), experiment TEXT NOT NULL)""",
)


@dataclass(frozen=True)
class VectorSpec:
    model: str
    revision: str
    format: str
    dimension: int
    prep: str

    @property
    def key(self) -> str:
        payload = json.dumps(asdict(self), sort_keys=True)
        return hashlib.sha256(payload.encode()).hexdigest()


def digest(record: Record) -> str:
    return hashlib.sha256(record.passage().encode()).hexdigest()


def vector_bytes(vector) -> bytes:
    data = array("f", vector)
    if sys.byteorder != "little":
        data.byteswap()
    return data.tobytes()


def decode_vector(blob: bytes, spec: VectorSpec) -> array | None:
    if len(blob) != spec.dimension * 4:
        return None
    data = array("f", blob)
    if sys.byteorder != "little":
        data.byteswap()
    norm = sum(v * v for v in data)
    return data if math.isfinite(norm) and .98 <= norm <= 1.02 else None


class Repository:
    def __init__(self, store):
        self.store = store

    @contextmanager
    def transaction(self):
        with self.store._lock:
            db = self.store._db
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise

    def migrate(self, statements=SCHEMA) -> None:
        with self.transaction() as db:
            db.execute(SCHEMA[0])
            versions = [r[0] for r in db.execute("SELECT version FROM mem2_schema")]
            if versions == [SCHEMA_VERSION]:
                return
            if versions:
                raise sqlite3.DatabaseError("unsupported memory schema")
            for ddl in statements[1:]:
                db.execute(ddl)
            db.execute("INSERT INTO mem2_schema VALUES(?)", (SCHEMA_VERSION,))

    def synchronize(self, records: dict[str, Record], spec: VectorSpec | None) -> None:
        with self.transaction() as db:
            previous = dict(db.execute("SELECT id,digest FROM mem2_records"))
            db.executemany("DELETE FROM mem2_records WHERE id=?", ((key,) for key in previous.keys() - records.keys()))
            for key, record in records.items():
                current = digest(record)
                source_message = int(key.split(":", 1)[1]) if key.startswith("chat:") else None
                if source_message is not None:
                    message = db.execute("SELECT text FROM messages WHERE id=?", (source_message,)).fetchone()
                    if message is None or short(display_text(message[0]), 1300) != record.text:
                        continue
                if key in previous and previous[key] != current:
                    db.execute("DELETE FROM mem2_records WHERE id=?", (key,))
                attrs = record.attributes
                metadata = {"origin": record.origin_type, "received": record.received, "source": record.source,
                            "source_date": record.source_date,
                            "status": record.status, "confidence": record.confidence, "replacement": record.replaces,
                            "entities": sorted(attrs.entities), "versions": sorted(attrs.versions),
                            "dates": sorted(attrs.dates), "periods": sorted(attrs.periods),
                            "compatible": sorted(record.compatible)}
                db.execute("INSERT INTO mem2_records VALUES(?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET "
                           "metadata=excluded.metadata,kind=excluded.kind "
                           "WHERE metadata<>excluded.metadata OR kind<>excluded.kind",
                           (key, current, record.kind, json.dumps(metadata, ensure_ascii=False), source_message))
            if spec is not None:
                db.execute("DELETE FROM mem2_jobs WHERE space<>?", (spec.key,))
                db.execute(
                    "INSERT OR IGNORE INTO mem2_jobs(record_id,space,digest,queued) "
                    "SELECT rec.id,?,rec.digest,? FROM mem2_records rec WHERE NOT EXISTS "
                    "(SELECT 1 FROM mem2_vectors v WHERE v.record_id=rec.id AND v.space=? "
                    "AND v.mode='document' AND v.digest=rec.digest)", (spec.key, time.time(), spec.key))

    def jobs(self, spec: VectorSpec, limit: int, now: float) -> list:
        with self.store._lock:
            return list(self.store._db.execute(
                "SELECT j.record_id,j.digest,j.attempts FROM mem2_jobs j JOIN mem2_records r ON r.id=j.record_id "
                "WHERE j.space=? AND j.retry_at<=? AND j.digest=r.digest "
                "ORDER BY CASE r.kind WHEN 'lesson' THEN 0 WHEN 'note' THEN 1 ELSE 2 END, j.queued "
                "LIMIT ?", (spec.key, now, limit)))

    def delay(self, spec: VectorSpec, jobs: list, now: float) -> None:
        with self.transaction() as db:
            db.executemany("UPDATE mem2_jobs SET attempts=attempts+1,retry_at=? "
                           "WHERE record_id=? AND digest=? AND space=?",
                           ((now + min(3600, 30 * 2 ** min(j["attempts"], 7)), j["record_id"],
                             j["digest"], spec.key) for j in jobs))

    def save_vectors(self, spec: VectorSpec, jobs: list, vectors: list) -> int:
        saved = 0
        with self.transaction() as db:
            for job, vector in zip(jobs, vectors, strict=True):
                key, stamp = job["record_id"], job["digest"]
                blob = vector_bytes(vector)
                if decode_vector(blob, spec) is None:
                    raise ValueError("invalid vector")
                saved += db.execute(
                    "INSERT INTO mem2_vectors "
                    "SELECT id,?,?,?,?,?,?,'document',digest,?,'current',? FROM mem2_records "
                    "WHERE id=? AND digest=? ON CONFLICT(record_id,space,mode) DO UPDATE SET "
                    "digest=excluded.digest,indexed_at=excluded.indexed_at,vector=excluded.vector",
                    (spec.key, spec.model, spec.revision, spec.format, spec.dimension, spec.prep,
                     time.time(), blob, key, stamp)).rowcount
                db.execute("DELETE FROM mem2_jobs WHERE record_id=? AND digest=? AND space=?",
                           (key, stamp, spec.key))
        return saved

    def vectors(self, spec: VectorSpec, records: dict[str, Record], *, repair=True) -> dict[str, array]:
        bad = []
        vectors = {}
        space = spec.key
        with self.store._lock:
            rows = self.store._db.execute("SELECT record_id,digest,vector FROM mem2_vectors WHERE space=? "
                                          "AND dimension=? AND mode='document' AND state='current'",
                                          (space, spec.dimension)).fetchall()
        for key, stamp, blob in rows:
            if key not in records or digest(records[key]) != stamp:
                continue
            value = decode_vector(blob, spec)
            if value is None:
                bad.append((key, space, stamp, blob))
            else:
                vectors[key] = value
        if bad and repair:
            with self.transaction() as db:
                db.executemany("DELETE FROM mem2_vectors WHERE record_id=? AND space=? AND mode='document' "
                               "AND digest=? AND vector=?", bad)
        return vectors

    def reindex(self, spec: VectorSpec) -> None:
        with self.transaction() as db:
            db.execute("DELETE FROM mem2_vectors WHERE space=?", (spec.key,))
            db.execute("DELETE FROM mem2_jobs WHERE space=?", (spec.key,))

    def save_edges(self, edges: list[dict]) -> None:
        if not edges:
            return
        with self.transaction() as db:
            self._save_edges(db, edges)

    @staticmethod
    def _save_edges(db, edges: list[dict]) -> None:
        for edge in edges:
            if edge["kind"] not in EDGE_TYPES or edge["source_id"] == edge["target_id"]:
                continue
            left, right = edge["source_id"], edge["target_id"]
            ds = dict(db.execute("SELECT id,digest FROM mem2_records WHERE id IN (?,?)", (left, right)))
            if (ds.get(left), ds.get(right)) != (edge["source_digest"], edge["target_digest"]):
                continue
            db.execute(
                "INSERT INTO mem2_edges VALUES(?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(source_id,target_id,kind,origin) DO UPDATE SET "
                "confidence=excluded.confidence,status=excluded.status,evidence=excluded.evidence "
                "WHERE excluded.origin='owner' OR mem2_edges.status NOT IN ('verified','dismissed')",
                (left, right, edge["kind"], edge["origin"], edge["confidence"], edge["status"],
                 edge["evidence"], ds[left], ds[right], time.time()))

    def replace_study_context_edges(self, lesson: Record, edges: list[dict]) -> bool:
        with self.transaction() as db:
            row = db.execute("SELECT digest FROM mem2_records WHERE id=? AND kind='lesson'", (lesson.id,)).fetchone()
            if row is None or row[0] != digest(lesson):
                return False
            db.execute("DELETE FROM mem2_edges WHERE source_id=? AND origin='study_context'", (lesson.id,))
            self._save_edges(db, edges)
        return True

    def review_edge(self, relation: dict, marker: tuple[str, str, str], verdict: str | None) -> bool:
        source, target = relation["source_id"], relation["target_id"]
        with self.transaction() as db:
            stamps = dict(db.execute("SELECT id,digest FROM mem2_records WHERE id IN (?,?)", (source, target)))
            if (stamps.get(source), stamps.get(target)) != (relation["source_digest"], relation["target_digest"]):
                return False
            version = stamps[source] + stamps[target]
            self.store._set_memory_link_review(*marker, version, "dismissed" if verdict == "dismissed" else None)
            if verdict is None:
                db.execute("DELETE FROM mem2_edges WHERE source_id=? AND target_id=? AND kind=? AND origin='owner'",
                           (source, target, relation["kind"]))
            else:
                self._save_edges(db, [relation])
        return True

    def edges(self) -> list[dict]:
        with self.store._lock:
            return [dict(e) for e in self.store._db.execute(
                "SELECT e.* FROM mem2_edges e JOIN mem2_records s ON s.id=e.source_id AND s.digest=e.source_digest "
                "JOIN mem2_records t ON t.id=e.target_id AND t.digest=e.target_digest ORDER BY e.created DESC")]

    def summarize(self, key: str, summary: str, references: list[str]) -> None:
        with self.transaction() as db:
            db.execute("INSERT OR IGNORE INTO mem2_summaries VALUES(?,?,?)", (key, summary, time.time()))
            db.executemany("INSERT OR IGNORE INTO mem2_summary_sources VALUES(?,?)",
                           ((key, ref) for ref in references))

    def measure(self, metrics: dict) -> None:
        with self.transaction() as db:
            db.execute("INSERT INTO mem2_runs(at,metrics) VALUES(?,?)", (time.time(), json.dumps(metrics)))
            db.execute("DELETE FROM mem2_runs WHERE id <= (SELECT IFNULL(MAX(id),0)-1000 FROM mem2_runs)")

    def statistics(self) -> list[dict]:
        with self.store._lock:
            return [json.loads(row[0]) for row in self.store._db.execute("SELECT metrics FROM mem2_runs")]

    def propose(self, key: str, experiment: dict) -> None:
        with self.transaction() as db:
            db.execute("INSERT OR IGNORE INTO mem2_proposals VALUES(?,?,'pending',?)",
                       (key, time.time(), json.dumps(experiment, ensure_ascii=False)))

    def decide(self, key: str, approved: bool) -> bool:
        with self.transaction() as db:
            return bool(db.execute("UPDATE mem2_proposals SET status=? WHERE id=? AND status='pending'",
                                   ("approved" if approved else "rejected", key)).rowcount)

    def proposals(self) -> list[dict]:
        with self.store._lock:
            rows = list(self.store._db.execute(
                "SELECT id,created,status,experiment FROM mem2_proposals ORDER BY created DESC LIMIT 30"))
        return [{"id": row["id"], "created": row["created"], "status": row["status"],
                 "experiment": json.loads(row["experiment"])} for row in rows]

    def approved_profile(self, key: str) -> dict | None:
        with self.store._lock:
            row = self.store._db.execute("SELECT experiment FROM mem2_proposals WHERE id=? AND status='approved'",
                                         (key,)).fetchone()
        if row is None:
            return None
        try:
            payload = json.loads(row[0])
        except ValueError:
            return None
        return payload if isinstance(payload, dict) else None

    def active_profile(self, configured: Policy) -> tuple[str, Policy]:
        return self._resolved_profile(configured, self.store.get(PROFILE_KEY))

    @staticmethod
    def _resolved_profile(configured: Policy, saved) -> tuple[str, Policy]:
        if (isinstance(saved, dict) and isinstance(saved.get("id"), str)
                and saved.get("configured") == asdict(configured)):
            policy = tuned_policy(configured, saved.get("policy"))
            if policy is not None:
                return saved["id"], policy
        return "", configured

    def apply_profile(self, key: str, configured: Policy) -> str:
        with self.transaction() as db:
            row = db.execute("SELECT experiment FROM mem2_proposals WHERE id=? AND status='approved'",
                             (key,)).fetchone()
            if row is None:
                return "not_approved"
            saved = db.execute("SELECT value FROM kv WHERE key=?", (PROFILE_KEY,)).fetchone()
            try:
                stored_profile = json.loads(saved[0]) if saved else None
                experiment = json.loads(row["experiment"])
            except (ValueError, TypeError):
                return "unsupported"
            profile, current = self._resolved_profile(configured, stored_profile)
            if profile == key:
                return "applied"
            if not isinstance(experiment, dict) or experiment.get("protocol") != EXPERIMENT_PROTOCOL:
                return "unsupported"
            if experiment.get("base") != asdict(current):
                return "stale"
            policy = tuned_policy(current, experiment.get("proposal"))
            if policy is None or policy == current:
                return "unsupported"
            self.store._set(PROFILE_KEY, {"id": key, "configured": asdict(configured), "policy": asdict(policy)})
            return "applied"

    def rollback_profile(self) -> str:
        with self.transaction() as db:
            db.execute("DELETE FROM kv WHERE key=?", (PROFILE_KEY,))
        return "rolled_back"

    def lesson_outcomes(self) -> dict:
        return self.store.study_activity()

    def count(self) -> dict:
        with self.store._lock:
            db = self.store._db
            return {name: db.execute(f"SELECT count(*) FROM mem2_{name}").fetchone()[0]
                    for name in ("records", "vectors", "jobs", "edges", "runs", "proposals")}
