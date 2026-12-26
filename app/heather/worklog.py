"""Работа владельца и проверяемые действия. Храним ссылки на сообщения, без копии переписки."""
from __future__ import annotations

from contextlib import contextmanager
from decimal import Decimal
import hashlib
import re
import time

from .intent import aside, classify, goal_text

WAITING_IMAGE = "Картинка ещё в работе, пришлю результат отдельно"

SCHEMA = """
CREATE TABLE IF NOT EXISTS owner_jobs (
    mid INTEGER PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE,
    status TEXT NOT NULL CHECK(status IN ('queued','active','running','paused','check','done','cancelled')),
    updated REAL NOT NULL, next_step TEXT NOT NULL DEFAULT '', reason TEXT NOT NULL DEFAULT '',
    result_id INTEGER REFERENCES messages(id) ON DELETE SET NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS single_owner_job ON owner_jobs((1)) WHERE status IN ('active','running');
CREATE TABLE IF NOT EXISTS job_changes (
    mid INTEGER PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE,
    job INTEGER NOT NULL REFERENCES owner_jobs(mid) ON DELETE CASCADE
);
CREATE TRIGGER IF NOT EXISTS clear_old_plan AFTER DELETE ON job_changes BEGIN
    UPDATE owner_jobs SET next_step='',reason='Изменена история', status='check'
        WHERE mid=OLD.job AND status NOT IN ('done','cancelled');
END;
CREATE TABLE IF NOT EXISTS tool_attempts (
    turn TEXT NOT NULL, call TEXT NOT NULL, mid INTEGER REFERENCES messages(id) ON DELETE CASCADE,
    tool TEXT NOT NULL, action TEXT NOT NULL, status TEXT NOT NULL, updated REAL NOT NULL,
    PRIMARY KEY(turn,call)
);
CREATE INDEX IF NOT EXISTS attempts_ts ON tool_attempts(updated);
CREATE TABLE IF NOT EXISTS attempt_info (
    turn TEXT NOT NULL, call TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '',
    expected INTEGER DEFAULT 0, received INTEGER DEFAULT 0, verification TEXT DEFAULT '',
    PRIMARY KEY(turn,call), FOREIGN KEY(turn,call) REFERENCES tool_attempts(turn,call) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS image_receipts (
    ref TEXT PRIMARY KEY, mid INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS pending_by_owner ON pending_images(owner_id,delivered);
CREATE TABLE IF NOT EXISTS job_delivery (
    mid INTEGER PRIMARY KEY REFERENCES owner_jobs(mid) ON DELETE CASCADE,
    turn TEXT NOT NULL, final INTEGER NOT NULL, expected INTEGER NOT NULL
);
CREATE TRIGGER IF NOT EXISTS drop_delivery AFTER UPDATE OF status ON owner_jobs
WHEN NEW.status NOT IN ('running','check') BEGIN
    DELETE FROM job_delivery WHERE mid=NEW.mid;
END;
CREATE TRIGGER IF NOT EXISTS changed_delivery AFTER INSERT ON job_changes BEGIN
    DELETE FROM job_delivery WHERE mid=NEW.job;
END;
CREATE TABLE IF NOT EXISTS image_attempts (
    ref TEXT PRIMARY KEY, turn TEXT NOT NULL, call TEXT NOT NULL,
    expected INTEGER NOT NULL, immediate INTEGER NOT NULL DEFAULT 0,
    result TEXT NOT NULL DEFAULT 'pending',
    FOREIGN KEY(turn,call) REFERENCES tool_attempts(turn,call) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS image_call ON image_attempts(turn,call);
CREATE TABLE IF NOT EXISTS image_payments (
    ref TEXT PRIMARY KEY, ts REAL NOT NULL, cost TEXT, mid INTEGER REFERENCES messages(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS payments_ts ON image_payments(ts);
CREATE TABLE IF NOT EXISTS charge_links (
    ref TEXT PRIMARY KEY REFERENCES image_payments(ref) ON DELETE CASCADE,
    turn TEXT NOT NULL, call TEXT NOT NULL,
    FOREIGN KEY(turn,call) REFERENCES tool_attempts(turn,call) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS payment_call ON charge_links(turn,call);
CREATE TABLE IF NOT EXISTS observation_uses (
    reply INTEGER PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE,
    request INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    observation TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS condition_reminders (
    mid INTEGER PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE,
    kind TEXT NOT NULL, target INTEGER REFERENCES messages(id) ON DELETE CASCADE,
    armed INTEGER NOT NULL, offset INTEGER NOT NULL, until_pos INTEGER NOT NULL,
    due REAL NOT NULL DEFAULT 0
);
"""

class WorkLog:
    def __init__(self, store):
        self.store = store

    @contextmanager
    def write(self):
        with self.store._lock:
            db = self.store._db
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise

    def recover(self):
        # Автоматического старта после перезапуска нет, в том числе при запуске Study.
        with self.write() as db:
            db.execute("UPDATE owner_jobs SET status='check',reason='Шаг прервался. Проверь результат' "
                       "WHERE status='running'")
            db.execute("UPDATE owner_jobs SET status='paused',reason='После перезапуска' WHERE status='active'")
            db.execute("UPDATE tool_attempts SET status='unknown' WHERE status='started'")
            db.execute("UPDATE tool_attempts SET status='waiting' WHERE status='unknown' AND action='image' "
                       "AND (turn,call) IN (SELECT turn,call FROM image_attempts WHERE result='pending')")
            db.execute("DELETE FROM tool_attempts WHERE updated < ?", (time.time() - 30 * 86400,))

    def enqueue(self, mid):
        with self.write() as db:
            self.started(db, mid)
            return bool(db.execute(
                "INSERT OR IGNORE INTO owner_jobs(mid,status,updated) "
                "SELECT id,'queued',? FROM messages WHERE id=? AND role='user' AND source!='voice_unsure'",
                (time.time(), mid)).rowcount)

    @staticmethod
    def started(db, mid):
        db.execute("UPDATE reply_queue SET stage='started' WHERE message_id=? AND stage='queued'", (mid,))

    def revise(self, mid, change, *, paused=False):
        with self.write() as db:
            self.started(db, change)
            states = ("paused", "paused") if paused else ("active", "running")
            if not db.execute("INSERT OR IGNORE INTO job_changes(mid,job) SELECT ?,mid FROM owner_jobs "
                              "WHERE mid=? AND status IN (?,?)", (change, mid, *states)).rowcount:
                return False
            db.execute("UPDATE owner_jobs SET next_step='',updated=? WHERE mid=?", (time.time(), mid))
            return True

    def paused_jobs(self):
        with self.store._lock:
            return [r[0] for r in self.store._db.execute(
                "SELECT mid FROM owner_jobs WHERE status='paused' ORDER BY mid")]

    def claim(self, mid=None, *, resume=False):
        with self.write() as db:
            if db.execute("SELECT mid FROM owner_jobs WHERE status IN ('active','running')").fetchone():
                return None
            row = db.execute("SELECT mid,status FROM owner_jobs WHERE status IN ('queued','paused','check') "
                             "ORDER BY mid LIMIT 1").fetchone()
            if not row or (mid is not None and row['mid'] != mid):
                return None
            if db.execute("SELECT 1 FROM pending_images WHERE owner_id=? AND delivered=0", (row["mid"],)).fetchone():
                return None
            if row["status"] == "check" and not resume:
                return None
            if row["status"] == "paused" and not (resume or mid is not None):
                return None
            if row["status"] == "check":
                db.execute("UPDATE owner_jobs SET next_step='Перед продолжением проверь исход предыдущего шага. ' "
                           "|| reason || '. Не повторяй оплаченные или уже выполненные действия. ' || next_step "
                           "WHERE mid=? AND next_step NOT LIKE 'Перед продолжением проверь исход%'", (row["mid"],))
            db.execute("UPDATE owner_jobs SET status='active',updated=?,reason='' WHERE mid=?",
                       (time.time(), row["mid"]))
            return row["mid"]

    def deferred_ids(self):
        with self.store._lock:
            return {r[0] for r in self.store._db.execute(
                "SELECT mid FROM owner_jobs WHERE status IN ('queued','cancelled','check')")}

    def answered(self, mid):
        with self.store._lock:
            return self.store._db.execute(
                "SELECT 1 FROM messages WHERE id>? AND role='heather' AND source='chat' LIMIT 1", (mid,)
            ).fetchone() is not None

    def details(self, mid):
        with self.store._lock:
            db = self.store._db
            row = db.execute("SELECT j.*,m.text FROM owner_jobs j JOIN messages m ON m.id=j.mid "
                             "WHERE j.mid=?", (mid,)).fetchone()
            if not row:
                return None
            updates = db.execute("SELECT text,id FROM messages JOIN job_changes ON mid=id WHERE job=? "
                                 "ORDER BY mid", (mid,)).fetchall()
        goal = goal_text(row['text'])
        if updates:
            goal += "\nУточнения владельца\n" + "\n".join(u[0] for u in updates)
        return dict(row, goal=goal, revisions=[u["id"] for u in updates])

    def waiting(self, mid):
        with self.store._lock:
            return bool(self.store._db.execute("SELECT 1 FROM pending_images WHERE owner_id=? AND delivered=0",
                                               (mid,)).fetchone())

    def job_page(self, offset=0, size=20):
        with self.store._lock:
            db = self.store._db
            total = db.execute("SELECT count(*) FROM owner_jobs WHERE status NOT IN ('done','cancelled')").fetchone()[0]
            offset = min(max(0, offset // size), max(0, (total - 1) // size)) * size
            rows = db.execute("SELECT mid,status,reason,next_step FROM owner_jobs WHERE status NOT IN "
                              "('done','cancelled') ORDER BY mid LIMIT ? OFFSET ?", (size, offset)).fetchall()
            return [dict(row) for row in rows], total, offset

    def jobs(self, limit=20):
        with self.store._lock:
            rows = self.store._db.execute(
                "SELECT j.*,substr(m.text,1,300) AS text FROM owner_jobs j JOIN messages m ON j.mid=m.id "
                "WHERE j.status NOT IN ('done','cancelled') ORDER BY mid LIMIT ?", (limit,)).fetchall()
            return [dict(row) for row in rows]

    def change(self, mid, status, *, reason="", step=None, result=None, expected=None):
        with self.write() as db:
            return bool(db.execute(
                "UPDATE owner_jobs SET status=?,reason=?,next_step=coalesce(?,next_step),"
                "result_id=coalesce(?,result_id),updated=? WHERE mid=? AND status NOT IN ('done','cancelled') "
                "AND (? IS NULL OR status=?)",
                (status, reason[:240], step, result, time.time(), mid, expected, expected)).rowcount)

    def drawing_progress(self, ids):
        """Только числа из журнала генерации. Повторная проверка статуса не создаёт ещё один кадр."""
        if not ids:
            return {}
        with self.store._lock:
            rows = self.store._db.execute("""
                SELECT m.id, sum(i.received) received,
                       sum(CASE WHEN i.received>0 OR t.status='waiting' THEN i.expected ELSE 0 END) requested,
                       max(t.status IN ('started','unknown','waiting')) OR EXISTS (
                           SELECT 1 FROM pending_images WHERE owner_id=m.id AND delivered=0) pending
                FROM messages m LEFT JOIN tool_attempts t ON t.mid=m.id AND t.action='image'
                    AND t.tool IN ('mcp__mod_image_gen__generate_image','mcp__mod_image_gen__generate_images')
                LEFT JOIN attempt_info i USING(turn,call)
                WHERE m.id IN (""" + ",".join("?" for _ in ids) + ") GROUP BY m.id", ids).fetchall()
        return {row["id"]: dict(received=row["received"] or 0, requested=row["requested"] or 0,
                                pending=bool(row["pending"])) for row in rows
                if row["received"] is not None or row["pending"]}

    def describe(self, turn, call, detail, expected, received):
        with self.store._lock:
            self.store._db.execute(
                "INSERT INTO attempt_info(turn,call,detail,expected,received) "
                "SELECT turn,call,?,?,? FROM tool_attempts WHERE turn=? AND call=? "
                "ON CONFLICT(turn,call) DO UPDATE SET detail=excluded.detail,expected=excluded.expected,"
                "received=max(received,excluded.received)", (detail, expected, received, turn, call))

    def verified(self, note, *, turn=None, call=None, job=None):
        with self.write() as db:
            if job:
                row = db.execute("SELECT turn,call FROM image_attempts WHERE ref=?",
                                 (hashlib.sha256(job.encode()).hexdigest(),)).fetchone()
                if not row:
                    return
                turn, call = row
            db.execute("UPDATE attempt_info SET verification=substr(CASE WHEN verification='' THEN ? "
                       "ELSE verification || char(10) || ? END,1,1600) WHERE turn=? AND call=?",
                       (note, note, turn, call))

    def expect_delivery(self, mid, turn, final, expected):
        with self.write() as db:
            db.execute("INSERT OR REPLACE INTO job_delivery SELECT mid,?,?,? FROM owner_jobs "
                       "WHERE mid=? AND status='running' AND EXISTS (SELECT 1 FROM image_attempts i "
                       "JOIN tool_attempts t USING(turn,call) WHERE i.turn=? AND t.mid=? AND result='pending')",
                       (turn, int(final), expected, mid, turn, mid))

    def attempt(self, turn, call, mid, tool, action, status):
        # Не записываем аргументы и ответы инструментов. Повторные события используют тот же ключ.
        with self.store._lock:
            self.store._db.execute(
                "INSERT INTO tool_attempts SELECT ?,?,?,?,?,?,? WHERE ? IS NULL OR EXISTS "
                "(SELECT 1 FROM messages WHERE id=?) ON CONFLICT(turn,call) DO UPDATE SET "
                "status=excluded.status,updated=excluded.updated WHERE tool_attempts.status IN ('started','unknown','waiting','failed')",
                (turn, call, mid, tool[:120], action, status, time.time(), mid, mid))

    @staticmethod
    def link_image(db, job, turn, call, expected, immediate=0):
        db.execute(
            "INSERT INTO image_attempts(ref,turn,call,expected,immediate) "
            "SELECT ?,turn,call,?,? FROM tool_attempts JOIN pending_images ON owner_id=mid "
            "WHERE job=? AND delivered=0 AND turn=? AND call=? AND action='image' "
            "ON CONFLICT(ref) DO UPDATE SET immediate=excluded.immediate "
            "WHERE turn=excluded.turn AND call=excluded.call AND result='pending'",
            (hashlib.sha256(job.encode()).hexdigest(), expected, immediate, job, turn, call))

        WorkLog.charge_link(db, job, turn, call)

    @staticmethod
    def charge_link(db, ref, turn, call):
        db.execute("INSERT OR IGNORE INTO charge_links SELECT ref,turn,call FROM image_payments p,tool_attempts t "
                   "WHERE p.ref=? AND t.turn=? AND t.call=? AND t.action='image' AND p.mid IS t.mid",
                   (hashlib.sha256(ref.encode()).hexdigest(), turn, call))

    def image_progress(self, job, turn, call, expected, immediate):
        with self.store._lock:
            self.link_image(self.store._db, job, turn, call, expected, immediate)

    @staticmethod
    def unwatch(db, job):
        db.execute("DELETE FROM image_attempts WHERE ref=? AND result='pending'",
                   (hashlib.sha256(job.encode()).hexdigest(),))

    @staticmethod
    def received(db, job):
        ref = hashlib.sha256(job.encode()).hexdigest()
        return db.execute("SELECT 1 FROM image_receipts WHERE ref=?", (ref,)).fetchone()

    @staticmethod
    def delivered(db, job, success, result_id=None):
        # В той же транзакции, что и сообщение. Отдельное подтверждение модулю
        # после перезапуска не засчитает кадр второй раз.
        ref = hashlib.sha256(job.encode()).hexdigest()
        if result_id:
            db.execute("INSERT OR IGNORE INTO image_receipts VALUES (?,?)", (ref, result_id))
        row = db.execute("UPDATE image_attempts SET result=? WHERE ref=? AND result='pending' "
                         "RETURNING turn,call,expected,immediate",
                         ("ready" if success else "failed", ref)).fetchone()
        if not row:
            return
        pair = row["turn"], row["call"]
        pending, ready = db.execute(
            "SELECT sum(result='pending'),sum(result='ready') FROM image_attempts WHERE turn=? AND call=?",
            pair).fetchone()
        count = ready + row["immediate"]
        status = ("ok" if count >= row["expected"] else "waiting" if pending else
                  "partial" if count else "failed")
        db.execute("UPDATE tool_attempts SET status=?,updated=? WHERE turn=? AND call=? AND action='image'",
                   (status, time.time(), *pair))

        db.execute("UPDATE attempt_info SET received=? WHERE turn=? AND call=?", (count, *pair))
        # Не трогаем уже возобновлённое, изменённое или отменённое дело.
        tracking = db.execute(
            "SELECT d.* FROM job_delivery d JOIN owner_jobs j USING(mid) WHERE d.turn=? AND j.status='check' "
            "AND j.reason=? AND EXISTS (SELECT 1 FROM tool_attempts t WHERE t.mid=j.mid AND t.turn=d.turn "
            "AND t.call=?)", (pair[0], WAITING_IMAGE, pair[1])).fetchone()
        if not tracking or db.execute("SELECT 1 FROM image_attempts WHERE turn=? AND result='pending'",
                                      (pair[0],)).fetchone():
            return
        received, incomplete = db.execute(
            "SELECT coalesce(sum(received),0),sum(status<>'ok') FROM tool_attempts t "
            "LEFT JOIN attempt_info USING(turn,call) WHERE turn=? AND action='image'", (pair[0],)).fetchone()
        complete = not incomplete and received == tracking["expected"]
        done = complete and tracking["final"]
        note = ("Изображения доставлены" if done else "Картинки доставлены. Проверь остальные шаги" if complete
                else f"Доставлено {received} из {tracking['expected']}. Проверь результат без повторной оплаты")
        db.execute("UPDATE owner_jobs SET status=?,reason=?,result_id=coalesce(?,result_id),updated=? WHERE mid=?",
                   ("done" if done else "check", note, result_id if success else None, time.time(), tracking["mid"]))

    def payment(self, ref, cost, mid=None, attempt=None):
        if not isinstance(ref, str) or not 1 <= len(ref) <= 150:
            return
        if not isinstance(cost, str) or not re.fullmatch(r"[0-9]{1,9}(?:\.[0-9]{1,18})?", cost):
            cost = None
        with self.store._lock:
            self.record_payment(self.store._db, ref, cost, mid)
            if attempt:
                self.charge_link(self.store._db, ref, *attempt)

    @staticmethod
    def record_payment(db, ref, cost, mid):
        db.execute(
            "INSERT INTO image_payments SELECT ?,?,?,? WHERE ? IS NULL OR EXISTS "
            "(SELECT 1 FROM messages WHERE id=?) ON CONFLICT(ref) DO UPDATE SET "
            "cost=coalesce(image_payments.cost,excluded.cost)",
            (hashlib.sha256(ref.encode()).hexdigest(), time.time(), cost, mid, mid, mid))

    def expenses(self, since):
        with self.store._lock:
            costs = [r[0] for r in self.store._db.execute("SELECT cost FROM image_payments WHERE ts>=?", (since,))]
        return {"frames": len(costs), "unknown": costs.count(None),
                "rubles": format(sum((Decimal(c) for c in costs if c is not None), Decimal(0)), "f")}

    def low_rated(self, now=None):
        """Один совет, два разных ответа с минусом за неделю и ни одного плюса.
        Реакция на весь ответ — слабый сигнал, не повод менять правила владельца.
        """
        since = (time.time() if now is None else now) - 7 * 86400
        with self.store._lock:
            return {r[0] for r in self.store._db.execute(
                "SELECT observation FROM observation_uses u JOIN messages m ON u.reply=m.id "
                "WHERE m.ts>=? AND m.reaction<>0 GROUP BY observation "
                "HAVING max(m.reaction)<0 AND count(DISTINCT u.request)>=2", (since,))}

    def action_counts(self, since):
        with self.store._lock:
            return {(action, status): n for action, status, n in self.store._db.execute(
                "SELECT action,status,count(*) FROM tool_attempts WHERE updated>=? GROUP BY action,status",
                (since,))}

    def attempts(self, limit=8):
        with self.store._lock:
            return [dict(row) for row in self.store._db.execute(
                "SELECT tool,action,status,updated,t.rowid AS key,detail,expected,received,verification,"
                "(SELECT count(*) FROM image_attempts i WHERE i.turn=t.turn AND i.call=t.call AND result='pending') "
                "AS pending FROM tool_attempts t LEFT JOIN attempt_info USING(turn,call) "
                "ORDER BY updated DESC,t.rowid DESC LIMIT ?", (limit,))]

    def generations(self):
        with self.store._lock:
            entries = [dict(row) for row in self.store._db.execute(
                "SELECT turn,call,updated,status,expected,received,verification,"
                "(SELECT count(*) FROM image_attempts i WHERE i.turn=t.turn AND i.call=t.call AND result='pending') "
                "AS pending FROM tool_attempts t JOIN attempt_info USING(turn,call) WHERE action='image' "
                "AND expected>0 ORDER BY updated DESC,t.rowid DESC LIMIT 12")]
            for entry in entries:
                costs = [charge[0] for charge in self.store._db.execute(
                    "SELECT cost FROM charge_links JOIN image_payments USING(ref) WHERE turn=? AND call=?",
                    (entry.pop("turn"), entry.pop("call")))]
                entry.update(charged=len(costs), unpriced=costs.count(None),
                             rubles=format(sum((Decimal(c) for c in costs if c is not None), Decimal(0)), "f"))
            return entries
