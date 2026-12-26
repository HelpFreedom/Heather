"""SQLite: переписка, события, состояние.

История чата живёт здесь, а не в сессиях Claude: сессия может смениться (новый день,
перезапуск), а лента в окне остаётся одной бесконечной перепиской.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import threading
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path

from . import journal, library
from .worklog import WorkLog, SCHEMA as WORK_SCHEMA
from .study_outcomes import REPLY_WINDOW, reply_outcome
from .session_activity import REJECTED_IDS_KEY, rejected_ids

log = logging.getLogger("heather.store")

CONTACT_SOURCES = ("initiative", "followup")

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          REAL NOT NULL,
    role        TEXT NOT NULL,              -- user | heather | note (служебное в ленте)
    text        TEXT NOT NULL DEFAULT '',
    attachments TEXT NOT NULL DEFAULT '[]', -- [{path, name, mime, size}]
    source      TEXT NOT NULL DEFAULT 'chat', -- chat | initiative | deep
    reaction    INTEGER NOT NULL DEFAULT 0, -- +1 / -1 / 0
    unread      INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS messages_ts ON messages(ts);
CREATE TABLE IF NOT EXISTS phone_receipts (
    device TEXT NOT NULL,
    draft TEXT NOT NULL,
    message_id INTEGER NOT NULL UNIQUE REFERENCES messages(id) ON DELETE CASCADE,
    PRIMARY KEY(device, draft)
);
CREATE TABLE IF NOT EXISTS reply_queue (
    message_id INTEGER PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE,
    device TEXT NOT NULL,
    stage TEXT NOT NULL DEFAULT 'queued' CHECK(stage IN ('queued','started','tool'))
);
CREATE TABLE IF NOT EXISTS timer_inbox (
    token TEXT PRIMARY KEY, accepted REAL NOT NULL, body TEXT NOT NULL,
    stage TEXT NOT NULL CHECK(stage IN ('queued','retry','running','done'))
);
CREATE TABLE IF NOT EXISTS pending_images (
    job TEXT PRIMARY KEY,
    owner_id INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    created REAL NOT NULL, due REAL NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
    delivered INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS chat_sandbox_tools (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_message INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    name TEXT NOT NULL, description TEXT NOT NULL, sha256 TEXT NOT NULL, code TEXT NOT NULL,
    output TEXT NOT NULL DEFAULT 'numeric' CHECK(output IN ('numeric','public_text')),
    dependencies TEXT NOT NULL DEFAULT '[]',
    UNIQUE(name,sha256)
);
CREATE TRIGGER IF NOT EXISTS sandbox_tool_owner_edit AFTER UPDATE OF text ON messages
WHEN OLD.text<>NEW.text BEGIN
    DELETE FROM chat_sandbox_tools WHERE owner_message=OLD.id;
END;
CREATE TABLE IF NOT EXISTS events (
    id    INTEGER PRIMARY KEY AUTOINCREMENT,
    ts    REAL NOT NULL,
    kind  TEXT NOT NULL,
    data  TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS events_ts ON events(ts);
CREATE TABLE IF NOT EXISTS kv (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS study_cards (
    id           TEXT PRIMARY KEY,
    question_key TEXT NOT NULL UNIQUE,
    finished     REAL NOT NULL,
    applicable   INTEGER NOT NULL,
    data         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS study_cards_finished ON study_cards(finished);
CREATE TABLE IF NOT EXISTS study_trials (
    id TEXT PRIMARY KEY,
    branch TEXT NOT NULL,
    message_id INTEGER REFERENCES messages(id) ON DELETE CASCADE,
    method TEXT NOT NULL,
    scope TEXT NOT NULL,
    intent TEXT NOT NULL,
    started REAL NOT NULL,
    finished REAL,
    outcome TEXT
);
CREATE INDEX IF NOT EXISTS study_trials_method ON study_trials(method,scope);
CREATE TABLE IF NOT EXISTS study_uses (
    card_id    TEXT NOT NULL REFERENCES study_cards(id) ON DELETE CASCADE,
    message_id INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    reported   TEXT NOT NULL,
    owner      TEXT,
    evidence   TEXT NOT NULL,
    PRIMARY KEY(card_id, message_id)
);
CREATE INDEX IF NOT EXISTS study_uses_message ON study_uses(message_id);
CREATE TABLE IF NOT EXISTS study_use_replies (
    card_id    TEXT NOT NULL,
    message_id INTEGER NOT NULL,
    reply_id   INTEGER NOT NULL UNIQUE REFERENCES messages(id) ON DELETE CASCADE,
    outcome    TEXT NOT NULL CHECK(outcome IN ('success','error')),
    FOREIGN KEY(card_id,message_id) REFERENCES study_uses(card_id,message_id) ON DELETE CASCADE,
    PRIMARY KEY(card_id,message_id)
);
CREATE INDEX IF NOT EXISTS study_use_replies_message ON study_use_replies(message_id);
CREATE TRIGGER IF NOT EXISTS study_use_reply_edit AFTER UPDATE OF text,attachments ON messages
WHEN old.text <> new.text OR old.attachments <> new.attachments BEGIN
    DELETE FROM study_use_replies WHERE reply_id=old.id OR message_id=old.id;
END;
CREATE TRIGGER IF NOT EXISTS study_use_reply_forget AFTER DELETE ON study_use_replies BEGIN
    UPDATE study_uses SET owner=NULL WHERE card_id=old.card_id AND message_id=old.message_id AND owner='unattributed';
END;
CREATE TABLE IF NOT EXISTS memory_vectors (
    id          TEXT PRIMARY KEY,
    fingerprint TEXT NOT NULL,
    vector      BLOB NOT NULL
);
CREATE TRIGGER IF NOT EXISTS memory_message_delete AFTER DELETE ON messages BEGIN
    DELETE FROM memory_vectors WHERE id='chat:' || old.id;
END;
CREATE TRIGGER IF NOT EXISTS memory_similarity_delete AFTER DELETE ON messages BEGIN
    DELETE FROM memory_vectors WHERE id='similar:chat:' || old.id;
END;
CREATE TABLE IF NOT EXISTS study_relations (
    first_id  TEXT NOT NULL REFERENCES study_cards(id) ON DELETE CASCADE,
    second_id TEXT NOT NULL REFERENCES study_cards(id) ON DELETE CASCADE,
    kind      TEXT NOT NULL,
    note      TEXT NOT NULL,
    PRIMARY KEY(first_id, second_id, kind)
);
CREATE TABLE IF NOT EXISTS memory_link_reviews (
    first_id  TEXT NOT NULL,
    second_id TEXT NOT NULL,
    kind      TEXT NOT NULL,
    version   TEXT NOT NULL,
    verdict   TEXT NOT NULL CHECK(verdict IN ('confirmed', 'dismissed')),
    PRIMARY KEY(first_id, second_id, kind),
    CHECK(first_id < second_id)
);
CREATE INDEX IF NOT EXISTS memory_link_reviews_second ON memory_link_reviews(second_id);
CREATE TRIGGER IF NOT EXISTS memory_link_review_forget AFTER DELETE ON messages BEGIN
    DELETE FROM memory_link_reviews WHERE first_id='chat:' || old.id OR second_id='chat:' || old.id;
END;
CREATE TABLE IF NOT EXISTS study_link_checks (
    first_id  TEXT NOT NULL,
    second_id TEXT NOT NULL,
    kind      TEXT NOT NULL,
    verdict   TEXT NOT NULL CHECK(verdict IN ('confirmed', 'dismissed', 'uncertain')),
    reason    TEXT NOT NULL,
    PRIMARY KEY(first_id, second_id, kind),
    FOREIGN KEY(first_id, second_id, kind) REFERENCES study_relations ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS usage (              -- расход токенов: одна строка — реплика или вызов
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    ts       REAL NOT NULL,
    kind     TEXT NOT NULL,                     -- chat | initiative | duty | nerves | sleep | …
    model    TEXT NOT NULL,
    requests INTEGER NOT NULL DEFAULT 0,        -- запросов к модели
    inp      INTEGER NOT NULL DEFAULT 0,        -- вход без кэша
    cw       INTEGER NOT NULL DEFAULT 0,        -- записано в кэш
    cr       INTEGER NOT NULL DEFAULT 0,        -- прочитано из кэша
    out      INTEGER NOT NULL DEFAULT 0,        -- выход
    ctx      INTEGER NOT NULL DEFAULT 0         -- размер контекста последнего запроса
);
CREATE INDEX IF NOT EXISTS usage_ts ON usage(ts);
"""


# Полнотекстовый поиск по переписке (инструмент recall). Индекс ведут триггеры; стёртое
# (heather-ctl forget) уходит и из него.
# Общая форма для первичного наполнения, триггеров и rebuild после удаления.
def _fold_sql(column):
    return f"replace(replace({column}, 'Ё', 'Е'), 'ё', 'е')"


FTS = f"""
CREATE VIEW IF NOT EXISTS messages_lex AS SELECT id,{_fold_sql("text")} AS text FROM messages;
CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
    text, content='messages_lex', content_rowid='id', tokenize='unicode61');
CREATE TRIGGER IF NOT EXISTS messages_fts_ai AFTER INSERT ON messages BEGIN
    INSERT INTO messages_fts(rowid, text) VALUES (new.id, {_fold_sql("new.text")});
END;
CREATE TRIGGER IF NOT EXISTS messages_fts_ad AFTER DELETE ON messages BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, text) VALUES ('delete', old.id, {_fold_sql("old.text")});
END;
CREATE TRIGGER IF NOT EXISTS messages_fts_au AFTER UPDATE OF text ON messages BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, text) VALUES ('delete', old.id, {_fold_sql("old.text")});
    INSERT INTO messages_fts(rowid, text) VALUES (new.id, {_fold_sql("new.text")});
END;
"""


def _chat_prefix(text, stem):
    return int(bool(re.search(r"(?:^|[\W_])" + re.escape(stem), text.casefold().replace("ё", "е"))))


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        self.history_revision = 0
        with self._lock:
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA synchronous=NORMAL")
            self._db.execute("PRAGMA foreign_keys=ON")
            self._db.executescript(SCHEMA + WORK_SCHEMA + journal.SCHEMA + library.SCHEMA)
            self._db.create_function("chat_fold", 1, str.casefold, deterministic=True)
            journal.migrate(self._db)
            self.work = WorkLog(self)
            self._db.create_function("chat_prefix", 2, _chat_prefix, deterministic=True)
            self.fts = self._init_fts()

    def _init_fts(self):
        db = self._db
        old = db.execute("SELECT sql FROM sqlite_master WHERE name='messages_fts'").fetchone()
        rebuild = not old or "messages_lex" not in old[0]
        migrate = """
            DROP TRIGGER IF EXISTS messages_fts_ai;
            DROP TRIGGER IF EXISTS messages_fts_ad;
            DROP TRIGGER IF EXISTS messages_fts_au;
            DROP TABLE IF EXISTS messages_fts;
        """ if rebuild else ""
        try:
            db.executescript("BEGIN IMMEDIATE;\n" + migrate + FTS)
            if rebuild:
                db.execute("INSERT INTO messages_fts(messages_fts) VALUES('rebuild')")
            db.commit()
            return True
        except sqlite3.Error as exc:
            db.rollback()
            log.warning("Поиск по переписке без FTS5 (%s)", exc)
            return False

    def _tool_columns(self):
        return {row["name"] for row in self._db.execute("PRAGMA table_info(chat_sandbox_tools)")}

    @staticmethod
    def _tool_metadata(row):
        item = dict(row)
        item.setdefault("output", "numeric")
        item["dependencies"] = json.loads(item.get("dependencies", "[]"))
        return item

    def save_sandbox_tool(self, mid, owner_text, name, description, digest, code, output="numeric", dependencies=None):
        dependencies = [] if dependencies is None else dependencies
        if output not in ("numeric", "public_text") or dependencies not in ([], ["pycryptodomex"]):
            raise ValueError("Неизвестное окружение инструмента.")
        options = {"output": output, "dependencies": json.dumps(dependencies)}
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                columns = self._tool_columns()
                # Legacy catalogs stay readable without DDL. Add options on the first use that needs them.
                if "output" not in columns and output != "numeric":
                    self._db.execute("ALTER TABLE chat_sandbox_tools ADD COLUMN output TEXT NOT NULL "
                                     "DEFAULT 'numeric' CHECK(output IN ('numeric','public_text'))")
                    columns.add("output")
                if "dependencies" not in columns and dependencies:
                    self._db.execute("ALTER TABLE chat_sandbox_tools ADD COLUMN dependencies TEXT NOT NULL DEFAULT '[]'")
                    columns.add("dependencies")
                extra = [k for k in options if k in columns]
                fields = ["name", "description", "sha256", "code", *extra]
                values = (name, description, digest, code, *(options[k] for k in extra))
                # Conflict retries must not alter the return contract, required libraries, or provenance.
                match = " AND ".join(f"chat_sandbox_tools.{k}=excluded.{k}" for k in extra) or "1"
                row = self._db.execute(
                    f"INSERT INTO chat_sandbox_tools(owner_message,{','.join(fields)}) "
                    f"SELECT id,{','.join('?' for _ in fields)} FROM messages "
                    "WHERE id=? AND text=? AND role='user' AND source IN ('chat','voice') "
                    f"ON CONFLICT(name,sha256) DO UPDATE SET name=excluded.name WHERE {match} "
                    f"RETURNING {','.join(['id', 'name', 'description', 'sha256', *extra])}", (*values, mid, owner_text)).fetchone()
                if row is None:
                    raise ValueError("Исходная реплика изменилась или такой инструмент имеет другое окружение.")
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
        return self._tool_metadata(row)

    def sandbox_tool(self, tool_id):
        with self._lock:
            row = self._db.execute("SELECT * FROM chat_sandbox_tools WHERE id=?", (tool_id,)).fetchone()
        return self._tool_metadata(row) if row else None

    def has_sandbox_tool(self, tool_id):
        with self._lock:
            return self._db.execute("SELECT 1 FROM chat_sandbox_tools WHERE id=?", (tool_id,)).fetchone() is not None

    def sandbox_tools(self, before):
        with self._lock:
            columns = self._tool_columns()
            fields = [k for k in ("id", "name", "description", "sha256", "output", "dependencies") if k in columns]
            rows = self._db.execute(f"SELECT {','.join(fields)} FROM chat_sandbox_tools "
                                    "WHERE id<? ORDER BY id DESC LIMIT 21", (before,)).fetchall()
        return {"tools": [self._tool_metadata(row) for row in rows[:20]], "before": rows[19]["id"] if len(rows) > 20 else None}

    # --- kv ---
    def get(self, key: str, default=None):
        with self._lock:
            return self._get(key, default)

    def _get(self, key: str, default=None):
        row = self._db.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        if row is None:
            return default
        try:
            return json.loads(row[0])
        except ValueError:
            return default

    def set(self, key: str, value) -> None:
        with self._lock:
            self._set(key, value)
            if key == REJECTED_IDS_KEY:
                self.history_revision += 1

    def set_many(self, values: dict) -> None:
        """A session cutover must not leave the old provider ID with the new recovery data."""
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                for key, value in values.items():
                    self._set(key, value)
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            if REJECTED_IDS_KEY in values:
                self.history_revision += 1

    def _set(self, key: str, value) -> None:
        self._db.execute("INSERT INTO kv(key, value) VALUES(?, ?) "
                         "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                         (key, json.dumps(value, ensure_ascii=False)))

    def finish_study(self, key: str, state: dict, card: dict, *, topic: tuple[str, dict] | None = None) -> None:
        """Урок, картина темы и переход к следующему вопросу сохраняются вместе."""
        with self._lock:
            self._db.execute("BEGIN")
            try:
                self._db.execute("INSERT INTO study_cards VALUES(?, ?, ?, ?, ?)",
                                 (card["id"], card["question_key"], card["finished"],
                                  bool(card["source"] and card["method"] and card["practice"]),
                                  json.dumps(card, ensure_ascii=False)))
                if card.get("correction") and card.get("parent"):
                    old = self._db.execute("SELECT data FROM study_cards WHERE id=?",
                                           (card["parent"],)).fetchone()
                    if old:
                        parent = json.loads(old[0])
                        parent["superseded_by"] = card["id"]
                        self._db.execute("UPDATE study_cards SET applicable=0, data=? WHERE id=?",
                                         (json.dumps(parent, ensure_ascii=False), card["parent"]))
                self._set(key, state)
                if topic:
                    self._set(*topic)
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise

    def begin_trial(self, trial_id, branch, message_id, method, scope, intent, now):
        """Persist the exact operation and attribution before doing any I/O."""
        with self._lock:
            self._db.execute(
                "INSERT OR IGNORE INTO study_trials(id,branch,message_id,method,scope,intent,started) "
                "VALUES(?,?,?,?,?,?,?)",
                (trial_id, branch, message_id, method, scope, json.dumps(intent, ensure_ascii=False), now))
            row = self._db.execute("SELECT intent,outcome FROM study_trials WHERE id=?", (trial_id,)).fetchone()
        return json.loads(row["intent"]), json.loads(row["outcome"]) if row["outcome"] else None

    def practical_card(self, key):
        with self._lock:
            row = self._db.execute("SELECT data FROM study_cards WHERE json_extract(data,'$.experiment_key')=? "
                                   "ORDER BY finished DESC LIMIT 1", (key,)).fetchone()
        return json.loads(row[0]) if row else None

    def practical_attempt(self, trial_id):
        with self._lock:
            row = self._db.execute("SELECT intent,outcome FROM study_trials WHERE id=?", (trial_id,)).fetchone()
        if row:
            return json.loads(row["intent"]), json.loads(row["outcome"]) if row["outcome"] else None

    def trial_detail(self, prefix):
        with self._lock:
            rows = self._db.execute("SELECT id,branch,started,finished,intent,outcome FROM study_trials "
                                    "WHERE id GLOB ? LIMIT 2", (prefix + "*",)).fetchall()
        if len(rows) == 1:
            row = rows[0]
            return {"id": row["id"], "branch": row["branch"], "started": row["started"], "finished": row["finished"],
                    "intent": json.loads(row["intent"]), "outcome": json.loads(row["outcome"]) if row["outcome"] else None}

    def prepare_trial(self, trial_id, intent):
        with self._lock:
            self._db.execute("UPDATE study_trials SET intent=?,method=? WHERE id=? AND outcome IS NULL",
                             (json.dumps(intent, ensure_ascii=False), intent["method_id"], trial_id))

    def finish_trial(self, trial_id, outcome, now):
        with self._lock:
            self._db.execute("UPDATE study_trials SET outcome=?,finished=? WHERE id=? AND outcome IS NULL",
                             (json.dumps(outcome, ensure_ascii=False), now, trial_id))
            row = self._db.execute("SELECT outcome FROM study_trials WHERE id=?", (trial_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def trial_history(self, method, scope):
        with self._lock:
            rows = self._db.execute(
                "SELECT CASE WHEN json_extract(outcome,'$.hypothesis_rejected') THEN 'counterexample' "
                "ELSE coalesce(json_extract(outcome,'$.error'),json_extract(outcome,'$.status')) END FROM study_trials "
                "WHERE method=? AND scope=? AND finished IS NOT NULL ORDER BY finished DESC LIMIT 8",
                (method, scope)).fetchall()
        return [row[0] for row in rows]

    def retire_trials(self, branches, now):
        if not branches:
            return
        outcome = json.dumps({"status": "retired", "reason": "Ветка снята с очереди."}, ensure_ascii=False)
        with self._lock:
            self._db.execute("BEGIN")
            try:
                for branch in set(branches):
                    self._db.execute("UPDATE study_trials SET finished=?,outcome=? WHERE branch=? AND outcome IS NULL",
                                     (now, outcome, branch))
                    # Позднее событие модуля можно опознать и после ротации короткой очереди Study.
                    self._db.execute("INSERT OR IGNORE INTO kv(key,value) VALUES(?, 'true')",
                                     ("study_retired:" + branch,))
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise

    def trial_stats(self):
        with self._lock:
            rows = self._db.execute(
                "SELECT coalesce(json_extract(outcome,'$.status'),'pending') AS status,count(*) AS n,"
                "sum(coalesce(json_array_length(intent,'$.selected_lessons'),json_array_length(intent,'$.lessons'),0)>0) AS selected,"
                "sum(json_array_length(intent,'$.retrieved')>0) AS retrieved,"
                "sum(coalesce(json_extract(intent,'$.method_opportunity'),0)) AS eligible,"
                "sum(coalesce(json_extract(outcome,'$.method_applied'),0)) AS executed,"
                "sum(coalesce(json_extract(outcome,'$.assisted_application'),0)) AS assisted,"
                "sum(coalesce(json_extract(outcome,'$.transfer'),0)) AS transfers,"
                "sum(coalesce(json_extract(outcome,'$.reads'),0)) AS pages,"
                "sum(coalesce(json_extract(outcome,'$.active_seconds'),0)) AS active,"
                "sum(coalesce(json_extract(outcome,'$.fetch_seconds'),0)) AS fetch "
                "FROM study_trials GROUP BY status").fetchall()
        return [dict(row) for row in rows]

    def study_card(self, card_id: str) -> dict | None:
        with self._lock:
            row = self._db.execute("SELECT data FROM study_cards WHERE id=?", (card_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def study_has_question(self, question_key: str) -> bool:
        with self._lock:
            return self._db.execute("SELECT 1 FROM study_cards WHERE question_key=?",
                                    (question_key,)).fetchone() is not None

    def study_cards(self, limit: int = 12) -> list[dict]:
        with self._lock:
            rows = self._db.execute("SELECT data FROM study_cards ORDER BY finished DESC LIMIT ?",
                                    (limit,)).fetchall()
        return [json.loads(row[0]) for row in rows]

    def study_work_history(self, since: float) -> tuple[list[dict], dict]:
        """Only local work-turn observations and the newest studied signal per public topic."""
        with self._lock:
            turns = self._db.execute(
                "SELECT data FROM events WHERE kind='study.work_turn' AND ts>=? "
                "ORDER BY id DESC LIMIT 240", (since,)).fetchall()
            handled = self._db.execute(
                "SELECT json_extract(data,'$.learning_reason.focus'), "
                "coalesce(json_extract(data,'$.learning_reason.anchor'), ''), "
                "max(json_extract(data,'$.learning_reason.through')) FROM study_cards "
                "WHERE finished>=? AND json_type(data,'$.learning_reason.through')='integer' "
                "GROUP BY 1,2", (since,)).fetchall()
        return ([json.loads(row[0]) for row in reversed(turns)],
                {(focus, anchor): last for focus, anchor, last in handled})

    def study_search(self, stems: list[str], *, applicable: bool, limit: int) -> list[dict]:
        if not stems:
            return []
        score = " + ".join("(instr(' ' || question_key, ' ' || ?) > 0)" for _ in stems)
        with self._lock:
            rows = self._db.execute(
                f"SELECT data FROM (SELECT data, finished, {score} AS score FROM study_cards AS card "
                "WHERE applicable >= ? AND (? = 0 OR " + self._uncontested() +
                ")) WHERE score >= ? ORDER BY score DESC, finished DESC LIMIT ?",
                (*stems, int(applicable), int(applicable), 2 if applicable else 1, limit)).fetchall()
        return [json.loads(row[0]) for row in rows]

    @staticmethod
    def _uncontested() -> str:
        return ("NOT EXISTS (SELECT 1 FROM study_relations rel JOIN study_cards counterpart "
                "ON counterpart.id = CASE WHEN rel.first_id=card.id THEN rel.second_id "
                "ELSE rel.first_id END LEFT JOIN study_link_checks checked "
                "USING(first_id,second_id,kind) LEFT JOIN memory_link_reviews review "
                "ON review.kind=rel.kind AND review.first_id='lesson:' || min(rel.first_id,rel.second_id) "
                "AND review.second_id='lesson:' || max(rel.first_id,rel.second_id) "
                "WHERE rel.kind='conflict' AND counterpart.applicable=1 "
                "AND (rel.first_id=card.id OR rel.second_id=card.id) "
                "AND coalesce(review.verdict,checked.verdict)='confirmed')")

    def study_applicable(self, ids: list[str]) -> list[dict]:
        if not ids:
            return []
        with self._lock:
            placeholders = ",".join("?" for _ in ids)
            rows = self._db.execute(f"SELECT id,data FROM study_cards card WHERE id IN ({placeholders}) "
                                    "AND applicable=1 AND " + self._uncontested(), ids).fetchall()
        found = {row["id"]: json.loads(row["data"]) for row in rows}
        return [found[cid] for cid in ids if cid in found]

    def memory_messages(self, limit: int) -> list[dict]:
        rejected = rejected_ids(self)
        with self._lock:
            rows = self._db.execute(
                "SELECT id, ts, role, text FROM messages WHERE (source IN "
                "('chat','voice','voice_unsure','deep') OR (source='auto' AND EXISTS "
                "(SELECT 1 FROM study_uses WHERE message_id=messages.id))) AND role IN ('user','heather') "
                "AND length(trim(text)) >= 24 ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(row) for row in rows if row["id"] not in rejected]

    def memory_vectors(self) -> dict:
        with self._lock:
            rows = self._db.execute("SELECT id, fingerprint, vector FROM memory_vectors").fetchall()
        return {row["id"]: (row["fingerprint"], row["vector"]) for row in rows}

    def save_memory_vectors(self, rows: list[tuple]) -> None:
        with self._lock:
            self._db.executemany(
                "INSERT INTO memory_vectors(id,fingerprint,vector) VALUES(?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET fingerprint=excluded.fingerprint,vector=excluded.vector",
                rows)

    def remove_memory_vectors(self, keys) -> None:
        with self._lock:
            self._db.executemany("DELETE FROM memory_vectors WHERE id=?", ((key,) for key in keys))

    def study_usage(self, card_id: str) -> dict:
        with self._lock:
            totals = self._db.execute(
                "SELECT count(*) AS applied, count(CASE WHEN coalesce(owner,outcome,reported)='success' "
                "THEN 1 END) AS success, count(CASE WHEN coalesce(owner,outcome,reported)='error' "
                "THEN 1 END) AS errors, count(CASE WHEN coalesce(owner,outcome)='success' THEN 1 END) AS confirmed_success, "
                "count(CASE WHEN coalesce(owner,outcome)='error' THEN 1 END) AS confirmed_errors "
                "FROM study_uses LEFT JOIN study_use_replies USING(card_id,message_id) WHERE card_id=?", (card_id,)).fetchone()
            rows = self._db.execute(
                "SELECT message_id,reported,owner,evidence,outcome AS reply_outcome,reply_id "
                "FROM study_uses LEFT JOIN study_use_replies USING(card_id,message_id) "
                "WHERE card_id=? ORDER BY message_id DESC LIMIT 5", (card_id,)).fetchall()
        return {**dict(totals), "recent": [dict(row) for row in rows]}

    def study_feedback(self, card_id: str, message_id: int, result: str | None) -> bool:
        with self._lock:
            if result == "unattributed" and not self._db.execute(
                "SELECT 1 FROM study_use_replies WHERE card_id=? AND message_id=?", (card_id, message_id)
            ).fetchone():
                return False
            return self._db.execute("UPDATE study_uses SET owner=? WHERE card_id=? AND message_id=?",
                                    (result, card_id, message_id)).rowcount > 0

    def _study_feedback_from_reply(self, reply_id: int, text: str, outcome: str) -> None:
        with self._lock:
            reply = self._db.execute("SELECT ts FROM messages WHERE id=? AND role='user' AND source='chat' "
                                     "AND attachments='[]' AND text=?", (reply_id, text)).fetchone()
            if not reply:
                return
            previous = self._db.execute(
                "SELECT id,ts,role,source FROM messages WHERE id<? AND role IN ('user','heather') "
                "ORDER BY id DESC LIMIT 1", (reply_id,)).fetchone()
            if (not previous or previous["role"] != "heather" or previous["source"] not in ("chat", "deep", "auto")
                    or not 0 <= reply["ts"] - previous["ts"] <= REPLY_WINDOW):
                return
            uses = self._db.execute("SELECT card_id FROM study_uses WHERE message_id=? LIMIT 2", (previous["id"],)).fetchall()
            if len(uses) != 1:
                return
            self._db.execute("INSERT OR IGNORE INTO study_use_replies(card_id,message_id,reply_id,outcome) "
                             "VALUES(?,?,?,?)", (uses[0]["card_id"], previous["id"], reply_id, outcome))

    def study_graph_topics(self) -> list[dict]:
        with self._lock:
            rows = self._db.execute(
                "SELECT value FROM kv WHERE key IN ("
                "SELECT 'study_topic:' || json_extract(data,'$.topic_id') FROM ("
                "SELECT data FROM study_cards ORDER BY finished DESC LIMIT 800))").fetchall()
        return [json.loads(row[0]) for row in rows]

    def study_confirmed_uses(self) -> list[tuple[str, int, str]]:
        with self._lock:
            rows = self._db.execute("SELECT card_id,message_id,CASE WHEN owner IS NULL THEN 'reply' ELSE 'map' END AS via "
                                    "FROM study_uses LEFT JOIN study_use_replies USING(card_id,message_id) "
                                    "WHERE coalesce(owner,outcome)='success'").fetchall()
        return [(row["card_id"], row["message_id"], row["via"]) for row in rows]

    def study_activity(self) -> dict:
        with self._lock:
            cards = self._db.execute("SELECT count(*) AS cards, count(CASE WHEN applicable=1 THEN 1 END) "
                                     "AS applicable FROM study_cards").fetchone()
            uses = self._db.execute(
                "SELECT count(*) AS applied, count(owner) AS owner_feedback, "
                "count(CASE WHEN owner IS NULL AND outcome IS NOT NULL THEN 1 END) AS chat_feedback, "
                "count(CASE WHEN coalesce(owner,outcome,reported)='success' THEN 1 END) AS success, "
                "count(CASE WHEN coalesce(owner,outcome,reported)='error' THEN 1 END) AS errors, "
                "count(CASE WHEN reported='success' THEN 1 END) AS reported_success, "
                "count(CASE WHEN reported='error' THEN 1 END) AS reported_errors, "
                "count(CASE WHEN coalesce(owner,outcome)='success' THEN 1 END) AS confirmed_success, "
                "count(CASE WHEN coalesce(owner,outcome)='error' THEN 1 END) AS confirmed_errors "
                "FROM study_uses LEFT JOIN study_use_replies USING(card_id,message_id)").fetchone()
            retrievals, = self._db.execute("SELECT count(*) FROM events WHERE kind='study.retrieved'").fetchone()
        return {**dict(cards), **dict(uses), "retrievals": retrievals}

    def study_relations(self) -> list[dict]:
        with self._lock:
            rows = self._db.execute(
                "SELECT first_id,second_id,kind,note,checked.verdict AS check_verdict, "
                "checked.reason AS check_reason FROM study_relations rel LEFT JOIN study_link_checks checked "
                "USING(first_id,second_id,kind) ORDER BY rel.rowid DESC"
            ).fetchall()
        return [dict(row) for row in rows]

    def study_link_candidates(self, limit: int) -> list[dict]:
        with self._lock:
            rows = self._db.execute(
                "SELECT rel.first_id,rel.second_id,rel.kind,rel.note FROM study_relations rel "
                "LEFT JOIN study_link_checks checked USING(first_id,second_id,kind) "
                "LEFT JOIN memory_link_reviews review ON review.kind=rel.kind "
                "AND review.first_id='lesson:' || min(rel.first_id,rel.second_id) "
                "AND review.second_id='lesson:' || max(rel.first_id,rel.second_id) "
                "WHERE rel.kind IN ('related','conflict') AND checked.verdict IS NULL "
                "AND review.verdict IS NULL ORDER BY rel.rowid LIMIT ?", (limit,)
            ).fetchall()
        return [dict(row) for row in rows]

    def memory_link_reviews(self) -> list[dict]:
        with self._lock:
            rows = self._db.execute(
                "SELECT first_id,second_id,kind,version,verdict FROM memory_link_reviews").fetchall()
        return [dict(row) for row in rows]

    def review_memory_link(self, first: str, second: str, kind: str, version: str,
                           verdict: str | None) -> bool:
        with self._lock:
            if kind in ("related", "conflict"):
                lessons = (first.removeprefix("lesson:"), second.removeprefix("lesson:"))
                found = self._db.execute(
                    "SELECT 1 FROM study_relations WHERE kind=? AND "
                    "((first_id=? AND second_id=?) OR (second_id=? AND first_id=?))",
                    (kind, *lessons, *lessons)).fetchone()
                if not found:
                    return False
            self._set_memory_link_review(first, second, kind, version, verdict)
        return True

    def _set_memory_link_review(self, first: str, second: str, kind: str, version: str, verdict: str | None) -> None:
        if verdict is None:
            self._db.execute("DELETE FROM memory_link_reviews WHERE first_id=? AND second_id=? AND kind=?",
                             (first, second, kind))
        else:
            self._db.execute(
                "INSERT INTO memory_link_reviews(first_id,second_id,kind,version,verdict) VALUES(?,?,?,?,?) "
                "ON CONFLICT(first_id,second_id,kind) DO UPDATE SET version=excluded.version, verdict=excluded.verdict",
                (first, second, kind, version, verdict))

    def finish_study_maintenance(self, rows: list[tuple], report: dict, state: dict,
                                 checks: list[tuple] = ()) -> None:
        with self._lock:
            self._db.execute("BEGIN")
            try:
                for first, second, kind, note in rows:
                    self._db.execute(
                        "INSERT INTO study_relations VALUES(?,?,?,?) "
                        "ON CONFLICT(first_id,second_id,kind) DO UPDATE SET note=excluded.note",
                        (first, second, kind, note))
                    if kind == "duplicate":
                        old = self._db.execute("SELECT data FROM study_cards WHERE id=?",
                                               (second,)).fetchone()
                        card = json.loads(old[0])
                        if not card.get("superseded_by"):
                            card["superseded_by"] = first
                            self._db.execute(
                                "UPDATE study_cards SET applicable=0,data=? WHERE id=?",
                                (json.dumps(card, ensure_ascii=False), second))
                self._db.executemany(
                    "INSERT INTO study_link_checks(first_id,second_id,kind,verdict,reason) VALUES(?,?,?,?,?) "
                    "ON CONFLICT(first_id,second_id,kind) DO NOTHING", checks)
                old = self._db.execute("SELECT value FROM kv WHERE key='study_meta'").fetchone()
                reports = json.loads(old[0]) if old else []
                self._set("study_meta", (reports + [report])[-20:])
                self._set("study_maintenance", state)
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise

    def accept_timers(self, items):
        """Сначала фиксируем все таймеры, затем разрешаем датчику снять их с расписания."""
        now = time.time()
        fresh = []
        with self.work.write() as db:
            db.execute("DELETE FROM timer_inbox WHERE stage='done' AND accepted<?", (now - 90*86400,))
            for token, body in items:
                if db.execute("INSERT OR IGNORE INTO timer_inbox VALUES(?,?,?,'queued')",
                              (token, now, body)).rowcount:
                    fresh.append((token, body, False))
        return fresh

    def pending_timers(self):
        with self._lock:
            return [tuple(r) for r in self._db.execute(
                "SELECT token,body,stage FROM timer_inbox WHERE stage!='done' ORDER BY rowid")]

    def start_timers(self, keys):
        with self.work.write() as db:
            return [k for k in keys if db.execute(
                "UPDATE timer_inbox SET stage='running' WHERE token=? AND stage IN ('queued','retry')",
                (k,)).rowcount]

    @staticmethod
    def _finish_timers(db, keys):
        return db.executemany("UPDATE timer_inbox SET stage='done',body='' "
                              "WHERE token=? AND stage='running'", [(k,) for k in keys]).rowcount

    def finish_timers(self, keys, *, retry=False):
        with self.work.write() as db:
            if retry:
                db.executemany("UPDATE timer_inbox SET stage='retry' WHERE token=? AND stage='running'",
                               [(k,) for k in keys])
            else:
                self._finish_timers(db, keys)

    # В очереди ответов нет копии текста или вложений. Забывание сообщения убирает и задание.
    def pending_replies(self) -> list[dict]:
        with self._lock:
            return [dict(row) for row in self._db.execute(
                "SELECT message_id, device, stage FROM reply_queue ORDER BY message_id")]

    def reply_started(self, mid: int, *, tool=False) -> None:
        with self._lock:
            self._db.execute("UPDATE reply_queue SET stage=? WHERE message_id=? AND stage=?",
                             ("tool" if tool else "started", mid, "started" if tool else "queued"))

    def reply_finished(self, mid: int) -> None:
        with self._lock:
            self._db.execute("DELETE FROM reply_queue WHERE message_id=?", (mid,))

    def watch_image(self, job: str, mid: int, attempt=None) -> None:
        now = time.time()
        with self.work.write() as db:
            if self.work.received(db, job):
                return
            registered = db.execute("INSERT OR IGNORE INTO pending_images(job,owner_id,created,due) "
                                    "SELECT ?,id,?,? FROM messages WHERE id=? AND role='user'",
                                    (job, now, now + 15, mid))
            if registered.rowcount:
                self.work.record_payment(db, job, None, mid)
            if attempt:
                self.work.link_image(db, job, *attempt)

    def watching_image(self, job: str) -> bool:
        with self._lock:
            return self._db.execute("SELECT 1 FROM pending_images WHERE job=?", (job,)).fetchone() is not None

    def image_counts(self) -> tuple[int, int]:
        with self._lock:
            return tuple(self._db.execute("SELECT count(*) FILTER (WHERE delivered=0), "
                                          "count(*) FILTER (WHERE delivered=1) FROM pending_images").fetchone())

    def due_images(self, now: float) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._db.execute(
                "SELECT * FROM pending_images WHERE due <= ? ORDER BY due, rowid LIMIT 8", (now,))]

    def defer_image(self, job: str, due: float) -> None:
        with self._lock:
            self._db.execute("UPDATE pending_images SET due=?,attempts=attempts+1 WHERE job=?", (due, job))

    def close_image(self, job: str) -> None:
        with self.work.write() as db:
            self.work.unwatch(db, job)
            db.execute("DELETE FROM pending_images WHERE job=?", (job,))

    # --- сообщения ---
    def add_message(self, role: str, text: str, attachments=None, source="chat",
                    unread=False, ts: float | None = None, lesson_uses: dict | None = None,
                    receipt: tuple[str, str] | None = None, *, queue_device: str | None = None,
                    reply_to: int | None = None, image_job: str | None = None,
                    reminder: int | None = None, quote=None, observation: str | None = None,
                    timer_keys=()) -> dict:
        ts = ts or time.time()
        att = json.dumps(attachments or [], ensure_ascii=False)
        if receipt:
            queue_device = receipt[0]
        atomic = bool(timer_keys or role in ("user", "heather") or lesson_uses or queue_device is not None or reply_to is not None or image_job or reminder is not None)
        with self._lock:
            if atomic:
                self._db.execute("BEGIN IMMEDIATE")
            try:
                if timer_keys and self._finish_timers(self._db, timer_keys) != len(timer_keys):
                    self._db.execute("ROLLBACK")
                    return {}
                if reminder is not None and not self._db.execute(
                        "DELETE FROM condition_reminders WHERE mid=?", (reminder,)).rowcount:
                    self._db.execute("ROLLBACK")
                    return {}
                if image_job and not self._db.execute(
                        "UPDATE pending_images SET delivered=1 WHERE job=? AND delivered=0",
                        (image_job,)).rowcount:
                    self._db.execute("ROLLBACK")
                    return {}
                if receipt:
                    existing = self._db.execute(
                        "SELECT m.* FROM phone_receipts r JOIN messages m ON m.id=r.message_id "
                        "WHERE r.device=? AND r.draft=?", receipt).fetchone()
                    if existing:
                        self._db.execute("COMMIT")
                        old = _msg(existing)
                        # File size/mtime can change since delivery. Compare the attachment identities.
                        same = old["text"] == text and [a.get("path") for a in old["attachments"]] == [
                            a.get("path") for a in attachments or []]
                        return {"receipt_only": same}
                if role == "heather" and source in CONTACT_SOURCES:
                    # Счётчик и сообщение фиксируются вместе. Удаление текста не возвращает
                    # уже использованную возможность написать первой.
                    day, sent = self._contacts_on(ts)
                    self._set("daily_contacts", {"day": day, "sent": sent + 1})
                cur = self._db.execute(
                    "INSERT INTO messages(ts, role, text, attachments, source, unread) VALUES(?,?,?,?,?,?)",
                    (ts, role, text, att, source, int(unread)))
                mid = int(cur.lastrowid or 0)
                journal.index(self._db, mid, role, source, text, attachments)
                library.link(self._db, mid, quote)
                if image_job:
                    self.work.delivered(self._db, image_job, role == "heather" and bool(attachments), mid)
                if receipt:
                    self._db.execute("INSERT INTO phone_receipts VALUES(?,?,?)", (*receipt, mid))
                if queue_device is not None:
                    self._db.execute("INSERT INTO reply_queue(message_id,device) VALUES(?,?)", (mid, queue_device))
                if reply_to is not None:
                    self._db.execute("DELETE FROM reply_queue WHERE message_id=?", (reply_to,))
                    if observation:
                        self._db.execute(
                            "INSERT INTO observation_uses SELECT ?,id,? FROM messages WHERE id=? AND role='user'",
                            (mid, observation, reply_to))
                if lesson_uses:
                    self._db.executemany(
                        "INSERT INTO study_uses(card_id,message_id,reported,evidence) VALUES(?,?,?,?)",
                        ((cid, mid, result, evidence) for cid, (result, evidence) in lesson_uses.items()))
                if atomic:
                    self._db.execute("COMMIT")
            except BaseException:
                if atomic:
                    self._db.execute("ROLLBACK")
                raise
        if role == "user" and source == "chat" and not attachments and (outcome := reply_outcome(text)):
            try:
                self._study_feedback_from_reply(mid, text, outcome)
            except sqlite3.Error:
                log.warning("Не удалось учесть исход применения урока")
        return self.message(mid) or {}

    def update_message_text(self, mid: int, text: str) -> None:
        with self.work.write() as db:
            db.execute("UPDATE messages SET text=? WHERE id=?", (text, mid))
            db.execute("DELETE FROM memories WHERE mid=?", (mid,))
            row = db.execute("SELECT role,source,attachments FROM messages WHERE id=?", (mid,)).fetchone()
            if row:
                journal.index(db, mid, row[0], row[1], text, row[2] != '[]')
            self.history_revision += 1

    def add_attachments(self, mid: int, more: list) -> dict:
        msg = self.message(mid)
        atts = (msg["attachments"] if msg else []) + list(more)
        with self._lock:
            self._db.execute("UPDATE messages SET attachments=? WHERE id=?",
                             (json.dumps(atts, ensure_ascii=False), mid))
        return self.message(mid) or {}

    def delete_message(self, mid: int) -> None:
        with self._lock:
            self._db.execute("DELETE FROM messages WHERE id=?", (mid,))
            self.history_revision += 1

    def set_reaction(self, mid: int, value: int) -> None:
        with self._lock:
            self._db.execute("UPDATE messages SET reaction=? WHERE id=?", (value, mid))

    def mark_read(self) -> None:
        with self._lock:
            self._db.execute("UPDATE messages SET unread=0 WHERE unread=1")

    def unread_count(self) -> int:
        with self._lock:
            return self._db.execute("SELECT COUNT(*) FROM messages WHERE unread=1").fetchone()[0]

    def message(self, mid: int) -> dict | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM messages WHERE id=?", (mid,)).fetchone()
        return _msg(row) if row else None

    def messages(self, before_id: int | None = None, limit: int = 50, *, dialogue=False) -> list[dict]:
        """Последние limit сообщений (по возрастанию), старше before_id, если задан."""
        with self._lock:
            if dialogue:
                rows = self._db.execute(
                    "SELECT * FROM messages WHERE id<? AND role IN ('user','heather') "
                    "AND source IN ('chat','voice','voice_unsure','deep','initiative','followup','duty','image_delivery') "
                    "AND NOT EXISTS(SELECT 1 FROM owner_jobs WHERE mid=messages.id AND status IN ('queued','cancelled','check')) "
                    "ORDER BY id DESC LIMIT ?",
                    (before_id if before_id is not None else 2**63 - 1, limit)).fetchall()
            elif before_id:
                rows = self._db.execute(
                    "SELECT * FROM messages WHERE id<? ORDER BY id DESC LIMIT ?",
                    (before_id, limit)).fetchall()
            else:
                rows = self._db.execute(
                    "SELECT * FROM messages ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [_msg(r) for r in reversed(rows)]

    def messages_since(self, ts: float) -> list[dict]:
        with self._lock:
            rows = self._db.execute("SELECT * FROM messages WHERE ts>=? ORDER BY id",
                                    (ts,)).fetchall()
        return [_msg(r) for r in rows]

    def last_message(self, role: str | None = None) -> dict | None:
        with self._lock:
            if role:
                row = self._db.execute("SELECT * FROM messages WHERE role=? ORDER BY id DESC LIMIT 1",
                                       (role,)).fetchone()
            else:
                row = self._db.execute("SELECT * FROM messages ORDER BY id DESC LIMIT 1").fetchone()
        return _msg(row) if row else None

    def _contacts_on(self, ts: float) -> tuple[str, int]:
        """Под блокировкой хранилища. При переходе со старой версии учитываем историю."""
        midnight = datetime.fromtimestamp(ts).replace(hour=0, minute=0, second=0, microsecond=0)
        day = midnight.date().isoformat()
        saved = self._get("daily_contacts")
        if saved and saved["day"] == day:
            return day, saved["sent"]
        tomorrow = midnight + timedelta(days=1)
        sent = self._db.execute(
            "SELECT COUNT(*) FROM messages WHERE role='heather' AND source IN (?,?) AND ts>=? AND ts<?",
            (*CONTACT_SOURCES, midnight.timestamp(), tomorrow.timestamp())).fetchone()[0]
        return day, sent

    def contacts_on(self, ts: float) -> int:
        with self._lock:
            return self._contacts_on(ts)[1]

    def reactions_recent(self, limit: int = 30) -> list[dict]:
        """Последние её реплики первой с твоей реакцией — нервной системе для калибровки."""
        with self._lock:
            rows = self._db.execute(
                "SELECT ts, text, reaction FROM messages WHERE role='heather' AND source='initiative' "
                "ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    def reacted(self, limit: int = 60) -> list[dict]:
        """Её реплики с реакцией хозяина (👍 / 👎), новые первыми — для memory/samples.md."""
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM messages WHERE role='heather' AND reaction != 0 "
                "ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [_msg(r) for r in rows]

    # --- события ---
    def add_event(self, kind: str, data: dict | None = None, ts: float | None = None) -> None:
        with self._lock:
            self._db.execute("INSERT INTO events(ts, kind, data) VALUES(?,?,?)",
                             (ts or time.time(), kind, json.dumps(data or {}, ensure_ascii=False)))

    def observe_study_work_turn(self, message_id: int, kind: str) -> None:
        """Merge retried stream summaries under the surviving owner message's ID."""
        rank = {"ordinary_tool": 0, "slow_success": 1, "tool_error": 2}
        if kind not in rank or type(message_id) is not int:
            return
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                message = self._db.execute(
                    "SELECT ts FROM messages WHERE id=? AND role='user'", (message_id,)).fetchone()
                if message:
                    row = self._db.execute(
                        "SELECT id,json_extract(data,'$.kind') FROM events WHERE ts>=? "
                        "AND kind='study.work_turn' AND json_extract(data,'$.message_id')=? "
                        "ORDER BY id DESC LIMIT 1", (message[0], message_id)).fetchone()
                    data = json.dumps({"kind":kind, "message_id":message_id})
                    if row and rank[kind] > rank.get(row[1], -1):
                        self._db.execute("UPDATE events SET data=? WHERE id=?", (data, row[0]))
                    elif not row:
                        self._db.execute("INSERT INTO events(ts,kind,data) VALUES(?,'study.work_turn',?)",
                                         (max(time.time(), message[0]),data))
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise

    def check_events(self, kind: str, since: float) -> list[dict]:
        """Счётчики за весь период, независимо от частоты остальных событий."""
        with self._lock:
            rows = self._db.execute(
                "SELECT data FROM events WHERE ts>=? AND kind=? AND json_valid(data)", (since, kind)).fetchall()
        return [obj for row in rows if isinstance(obj := json.loads(row["data"]), dict)]

    def diary_snapshot(self, since):
        """Единый срез до обращения к модели. Новые строки с той же секундой останутся на следующий раз."""
        with self.work.write() as db:
            at = time.time()
            pos = self._get("diary_position")
            if isinstance(pos, dict) and pos.get("at") == since:
                messages = db.execute("SELECT * FROM messages WHERE id>? ORDER BY id", (pos["message"],))
                events = db.execute("SELECT * FROM events WHERE id>? ORDER BY id DESC LIMIT 300", (pos["event"],))
            else:  # первая сводка или явная смена временной границы
                messages = db.execute("SELECT * FROM messages WHERE ts>=? ORDER BY id", (since,))
                events = db.execute("SELECT * FROM events WHERE ts>=? ORDER BY id DESC LIMIT 300", (since,))
            rows = messages.fetchall()
            entries = events.fetchall()
            mark = {"at": at, "message": db.execute("SELECT coalesce(max(id),0) FROM messages").fetchone()[0],
                    "event": db.execute("SELECT coalesce(max(id),0) FROM events").fetchone()[0]}
        return {"at": at, "position": mark, "messages": [_msg(row) for row in rows],
                "events": self._events(entries)}

    def events_since(self, ts: float, limit: int = 400) -> list[dict]:
        with self._lock:
            rows = self._db.execute(
                "SELECT ts, kind, data FROM events WHERE ts>=? ORDER BY id DESC LIMIT ?",
                (ts, limit)).fetchall()
        return self._events(rows)

    @staticmethod
    def _events(rows):
        out = []
        for r in reversed(rows):
            try:
                data = json.loads(r["data"])
            except ValueError:
                data = {}
            out.append({"ts": r["ts"], "kind": r["kind"], "data": data})
        return out

    def prune_events(self, older_than: float) -> int:
        with self._lock:
            return self._db.execute("DELETE FROM events WHERE ts<?", (older_than,)).rowcount

    # --- поиск ---
    def search_messages(self, stems: list[str], limit: int = 8) -> list[dict]:
        """Реплики хозяина и её, где есть слова с такими началами: сначала те, где есть все,
        потом — где хоть одно. Служебные записки не ищутся."""
        stems = [s.casefold().replace("ё", "е") for s in stems if s]
        if not stems:
            return []
        excluded = rejected_ids(self)
        out, seen = [], set(excluded)
        with self._lock:
            quoted = ['"' + s.replace('"', "") + '"*' for s in stems]
            for joiner in (" AND ", " OR "):
                rows = None
                if self.fts:
                    try:
                        rows = self._db.execute(
                            "SELECT m.* FROM messages_fts f JOIN messages m ON m.id = f.rowid "
                            "WHERE messages_fts MATCH ? AND m.role != 'note' "
                            "ORDER BY bm25(messages_fts), m.id DESC LIMIT ?",
                            (joiner.join(quoted), limit + len(excluded))).fetchall()
                    except sqlite3.Error:
                        pass
                if rows is None:
                    clause = joiner.join("chat_prefix(text,?)" for _ in stems)
                    rows = self._db.execute(
                        f"SELECT * FROM messages WHERE role != 'note' AND ({clause}) "
                        "ORDER BY id DESC LIMIT ?", [*stems, limit + len(excluded)]).fetchall()
                for row in rows:
                    if row["id"] not in seen and len(out) < limit:
                        seen.add(row["id"])
                        out.append(_msg(row))
                if len(out) >= limit or len(stems) == 1:
                    break
        return out

    def neighbor(self, mid: int, step: int) -> dict | None:
        """Соседняя реплика (step=+1 — следующая, −1 — предыдущая), не служебная."""
        with self._lock:
            row = self._db.execute(
                "SELECT * FROM messages WHERE role != 'note' AND id " +
                ("> ? ORDER BY id LIMIT 1" if step > 0 else "< ? ORDER BY id DESC LIMIT 1"),
                (mid,)).fetchone()
        return _msg(row) if row else None

    # --- забыть период, копия ---
    def messages_between(self, since: float, until: float) -> list[dict]:
        with self._lock:
            rows = self._db.execute("SELECT * FROM messages WHERE ts>=? AND ts<=? ORDER BY id",
                                    (since, until)).fetchall()
        return [_msg(r) for r in rows]

    def attachment_paths(self) -> set[str]:
        with self._lock:
            rows = self._db.execute("SELECT attachments FROM messages WHERE attachments IS NOT NULL")
            return {a["path"] for (raw,) in rows for a in json.loads(raw or "[]")
                    if isinstance(a, dict) and isinstance(a.get("path"), str)}

    def delete_range(self, since: float, until: float) -> dict:
        """Стереть переписку и события за период. Расход токенов остаётся: в нём нет слов."""
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                m = self._db.execute("DELETE FROM messages WHERE ts>=? AND ts<=?", (since, until)).rowcount
                e = self._db.execute("DELETE FROM events WHERE ts>=? AND ts<=?", (since, until)).rowcount
                self._db.execute("UPDATE timer_inbox SET stage='done',body='' WHERE accepted BETWEEN ? AND ?",
                                 (since, until))
                self._db.execute("DELETE FROM tool_attempts WHERE updated BETWEEN ? AND ?", (since, until))
                self._db.execute("DELETE FROM image_payments WHERE ts BETWEEN ? AND ?", (since, until))
                if m and self.fts:
                    # FTS5 сохраняет удалённые слова в активных сегментах даже после VACUUM.
                    self._db.execute("INSERT INTO messages_fts(messages_fts) VALUES('rebuild')")
                self._db.commit()
            except BaseException:
                self._db.rollback()
                raise
            self.history_revision += 1
        return {"messages": m, "events": e}

    def compact(self) -> None:
        """Стёртое не должно остаться в журнале WAL и свободных страницах файла."""
        with self._lock:
            self._db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            self._db.execute("VACUUM")
            self._db.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def backup(self, dest: Path) -> None:
        """Целая копия базы в файл dest (штатная копия SQLite, базу не останавливает)."""
        dest.parent.mkdir(parents=True, exist_ok=True)
        # Уникальный закрытый файл. Отказ диска не должен затирать последнюю исправную копию.
        with tempfile.TemporaryDirectory(dir=dest.parent, prefix=".backup-") as d:
            tmp = Path(d) / "snapshot.db"
            tmp.touch(mode=0o600)
            out = sqlite3.connect(str(tmp))
            try:
                with self._lock:
                    self._db.backup(out)
                if out.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    raise sqlite3.DatabaseError("Копия истории повреждена")
                out.execute("PRAGMA journal_mode=DELETE")
            finally:
                out.close()
            tmp.replace(dest)

    # --- расход ---
    def add_usage(self, kind: str, model: str, requests: int = 1, inp: int = 0, cw: int = 0,
                  cr: int = 0, out: int = 0, ctx: int = 0, ts: float | None = None) -> None:
        with self._lock:
            self._db.execute(
                "INSERT INTO usage(ts, kind, model, requests, inp, cw, cr, out, ctx) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (ts or time.time(), kind, model, int(requests), int(inp), int(cw), int(cr),
                 int(out), int(ctx)))

    def usage_since(self, ts: float, until: float | None = None) -> list[dict]:
        """Расход с момента ts (до until, если задан), сложенный по виду и модели."""
        with self._lock:
            rows = self._db.execute(
                "SELECT kind, model, COUNT(*) AS turns, SUM(requests) AS requests, SUM(inp) AS inp, "
                "SUM(cw) AS cw, SUM(cr) AS cr, SUM(out) AS out, MAX(ctx) AS ctx "
                "FROM usage WHERE ts>=? AND ts<? GROUP BY kind, model ORDER BY kind, model",
                (ts, until if until is not None else 1e18)).fetchall()
        return [dict(r) for r in rows]

    def prune_usage(self, older_than: float) -> int:
        with self._lock:
            return self._db.execute("DELETE FROM usage WHERE ts<?", (older_than,)).rowcount


def _msg(row: sqlite3.Row) -> dict:
    d = dict(row)
    try:
        d["attachments"] = json.loads(d.get("attachments") or "[]")
    except ValueError:
        d["attachments"] = []
    d["unread"] = bool(d.get("unread"))
    return d
