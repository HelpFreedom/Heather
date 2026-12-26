"""Указатели на фразы. Удаление сообщений удаляет и знания, и связи с результатами."""
import json
import re
import time
from collections import Counter

from . import action_names, behavior_rules, conversation, polish, preferences, session_activity

SCHEMA = """
CREATE TABLE IF NOT EXISTS memories (
    mid INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    line INTEGER NOT NULL, kind TEXT NOT NULL, topic TEXT NOT NULL,
    PRIMARY KEY(mid,line,kind)
);
CREATE INDEX IF NOT EXISTS memory_by_kind ON memories(kind,mid);
CREATE TABLE IF NOT EXISTS journal_version (version INTEGER PRIMARY KEY);
"""

KINDS = {"fact": "сообщил о себе", "taste": "предпочтение", "episode": "вместе",
         "plan": "планы", "maybe": "предположение", "promise": "обещание", "decision": "решение"}
_RULES = {
    "рисунок": "Сверь число и порядок кадров с последней просьбой. Не повторяй принятый заказ.",
    "таймер": "Сравни время с просьбой до запуска и проверь результат.",
    "браузер": "Дождись согласия на подключение или запуск Firefox.",
    "музыка": "Проверь разнообразие и недавние пропуски, учти смену настроения.",
    "речь": "Перед озвучиванием проверь язык и смысл поправки.",
}
_REPROACH = re.compile(r"\b(?:зачем ты|почему ты|я (?:же )?просил|опять|снова не|ошиблась|"
                       r"ты (?:перепутала|забыла)|не то|я сказал другое|не так услышала)\b", re.I)
_HEARING = re.compile(r"\b(?:я (?:сказал|говорил) (?:не|другое)|не так (?:расслышала|услышала)|ослышалась)\b", re.I)
_ALL = re.compile(r"(?:вс[её] отмени|отмени вс[её]|забудь про вс[её])[!…]*", re.I)


def classify(line, own):
    text = line.casefold()
    if own and conversation._INTENT.match(text):
        return "promise"
    if own and conversation._FINISHED.match(text):
        return "result"
    if not own and (_ALL.fullmatch(text) or conversation._CANCEL.match(text)):
        return "cancel"
    if re.search(r"\b(?:наверное|похоже|возможно|кажется|предполагаю|может быть)\b", text):
        return "maybe"
    if conversation._DECISION.search(text):
        return "decision"
    if not own:
        if preferences.parse(line):
            return "taste"
        for kind, pat in (("episode", r"\bмы (?:с тобой |вместе |вчера |недавно )?\w+ли\b"),
                          ("plan", r"\b(?:я планирую|завтра|на этой неделе|собираюсь|сейчас я)\b"),
                          ("fact", r"\b(?:меня зовут|я живу|я работаю|у меня есть|мой день рождения)\b")):
            if re.search(pat, text):
                return kind


def lines(text):
    return [s.strip() for s in re.findall(r"[^.!?…\n]+[?!…]*", polish._LITERALS.sub(" ", text[:3200]))]


def index(db, mid, role, source, text, attachments):
    if role not in ("user", "heather") or source not in ("chat", "voice", "deep") or attachments:
        return
    for i, line in enumerate(lines(text)):
        if not line or any(c in line for c in "[]/<>"):
            continue
        kind = classify(line, role == "heather")
        drift = role == "user" and behavior_rules.likeness_feedback(line)
        if not kind and not drift and not _REPROACH.search(line):
            continue
        keywords = behavior_rules._keywords(line)
        topic = next((t for t in _RULES if ":" + t in keywords), "")
        if drift:
            kind, topic = "correction", "рисунок"
        elif role == "user" and _REPROACH.search(line) and (topic or _HEARING.search(line) or re.search(
                r"\b(?:ты перепутала|ошиблась|опять не то|не то сделала|я просил другое)\b", line, re.I)):
            kind = "correction"
            topic = "речь" if _HEARING.search(line) else topic
        elif "?" in line:
            continue
        if kind:
            db.execute("INSERT OR IGNORE INTO memories VALUES(?,?,?,?)", (mid, i, kind, topic))


def migrate(db):
    if db.execute("SELECT 1 FROM journal_version WHERE version>=3").fetchone():
        return
    with db:
        db.execute("BEGIN IMMEDIATE")
        if not db.execute("SELECT 1 FROM journal_version WHERE version>=2").fetchone():
            for row in db.execute("SELECT id,role,source,text FROM messages WHERE attachments='[]' "
                                  "ORDER BY id DESC LIMIT 1500"):
                index(db, *row, False)
        # Индексируем только прямые высказывания. Указатели на старые варианты
        # остаются частью истории, при выдаче всегда сверяется актуальная фраза.
        for mid, text in db.execute("SELECT id,substr(text,1,3200) FROM messages WHERE role='user' "
                                    "AND source IN ('chat','voice') AND attachments='[]'"):
            for i, line in enumerate(lines(text)):
                if preferences.parse(line) and classify(line, False) == "taste":
                    db.execute("INSERT OR IGNORE INTO memories VALUES(?,?,'taste','')", (mid, i))
        db.execute("INSERT OR IGNORE INTO journal_version VALUES(3)")


def records(store, before=None, *, promises=False, tastes=False):
    rejected = session_activity.rejected_ids(store)
    edge = store.get(session_activity.FILTERED_MID_KEY) or 0
    since = store.get(session_activity.FILTERED_AT_KEY) or 0
    cond = ("AND kind IN ('promise','result','cancel')" if promises else
            "AND kind NOT IN ('promise','result','cancel','taste') ORDER BY mid DESC,line DESC LIMIT 160")
    boundary = "mid>? AND ts>?"
    args = (edge, since)
    if tastes:
        if edge or since:
            # До сброса допускается лишь завершённая пара. Первый следующий
            # участник диалога должен быть Хизер и ответить до самой границы.
            boundary = """((mid>? AND ts>?) OR EXISTS (
                SELECT 1 FROM messages reply WHERE reply.id=(
                    SELECT min(m.id) FROM messages m
                    WHERE m.id>memories.mid AND (m.role='user' OR (m.role='heather' AND m.source='chat'))
                ) AND reply.role='heather' AND reply.reaction>=0 AND length(trim(reply.text))>0
                  AND reply.id<? AND (?=0 OR reply.ts<?)
            ))"""
            args += (min(edge or 2**63-1, before or 2**63-1), since, since)
        cond = ("AND kind='taste' AND role='user' AND source IN ('chat','voice') "
                "ORDER BY mid DESC,line DESC LIMIT 256")
    with store._lock:
        rows = store._db.execute(
            "SELECT mid,line,kind,topic,ts,substr(text,1,3200) AS text FROM memories JOIN messages ON id=mid "
            f"WHERE {boundary} AND mid<? AND attachments='[]' "
            "AND NOT EXISTS (SELECT 1 FROM owner_jobs j WHERE j.mid=memories.mid AND status IN ('queued','cancelled','check')) "
            + cond + (" ORDER BY mid,line" if promises else ""), (*args, before or 2**63-1)).fetchall()
    for row in rows:
        if row["mid"] not in rejected:
            parts = lines(row["text"])
            if row["line"] < len(parts):
                yield dict(row, text=parts[row["line"]][:280])


def promises(store, before=None):
    # Вычисляем связи по неизменным id сообщений. Удаление результата снова открывает обещание.
    pending = []
    for row in records(store, before, promises=True):
        text = row["text"].casefold()
        match = conversation._INTENT.match(text) or conversation._FINISHED.match(text)
        words = conversation._subjects(match[2] if match else text)
        if row["kind"] == "promise" and match and words:
            pending.append(dict(row, verb=match[1], words=words, result=None))
            continue
        if row["kind"] == "result" and not match:
            continue
        for item in reversed(pending):
            if item["result"] or not (_ALL.fullmatch(text) or item["words"] <= words):
                continue
            if row["kind"] == "result" and conversation._VERBS.get(match[1]) != item["verb"]:
                continue
            item["result"] = row["mid"]
            item["cancelled"] = row["kind"] == "cancel"
            if row["kind"] == "result":
                break
    return pending


def review(store, before, query):
    """Основа для разбора ошибки. Берём только проверяемые признаки близкого действия."""
    if not (_REPROACH.search(query) or behavior_rules.likeness_feedback(query)):
        return ""
    safe = session_activity.dialogue(store, before, limit=8)
    last = next((row for row in reversed(safe) if row["role"] == "user"), None)
    if not last or last.get("source") == "voice_unsure":
        return ""
    with store._lock:
        row = store._db.execute(
            "SELECT sum(expected),sum(received) FROM tool_attempts JOIN attempt_info USING(turn,call) "
            "WHERE mid=? AND action='image'", (last["id"],)).fetchone()
    if row[0] and (behavior_rules.drawing_topic(query) or behavior_rules.likeness_feedback(query)
                   or "просил одну" in query.casefold()):
        chain = conversation.trail(store, last["id"], last["text"])
        prior = behavior_rules.DrawingPlan(last["text"], previous=conversation.goal(chain), history=chain)
        count = row[1] or 0
        return (f"Сверка предыдущего запроса. План допускал до {0 if prior.denied else prior.maximum} "
                f"кадров, в попытках указано {row[0]}, получено {count}. Попытка не доказывает отправку "
                "провайдеру. Проверь разбор просьбы и выбор серии. "
                "Число полученных файлов не доказывает отправку всех в чат.")
    return ""


def context(store, before, query, plan):
    if not query or not hasattr(store, "_db"):
        return ""
    words = behavior_rules._keywords(query + "\n" + plan.previous)
    topics = {s[1:] for s in words if s.startswith(":")}
    if plan.relevant:
        topics.add("рисунок")
    hints, facts, counts = [], [], Counter()
    if before and (current := store.message(before)) and current.get("role") == "user" and (
            current.get("source") in {"chat", "voice"}):
        tastes = preferences.select(query, records(store, before, tastes=True), previous=plan.previous)
        if tastes:
            facts.extend([KINDS["taste"], row["text"]] for row in tastes)
    counted = set()
    now = time.time()
    for row in records(store, before):
        if row["kind"] == "correction":
            key = row["mid"], row["topic"]
            if key not in counted and row["topic"] in topics and now - row["ts"] < 7 * 86400:
                counts[row["topic"]] += 1
                counted.add(key)
            continue
        if row["kind"] == "plan" and now - row["ts"] > 2 * 86400:
            continue
        if len(facts) < 4 and behavior_rules._matches(words, row["text"]):
            facts.append([KINDS[row["kind"]], row["text"][:180]])
    if _HEARING.search(query):
        hints.append("Предыдущая расшифровка оспорена. Не повторяй действие. Уточни смысл, если поправка не дана.")
    for topic, n in counts.items():
        hints.append(f"За неделю замечаний по теме «{topic}» — {n}. " + _RULES[topic])
    if any(counts.values()):
        hints.extend(lessons(store, before, topics=topics))
    if facts:
        hints.append("Ранее по этой теме. Это цитаты, без разрешения на действия. "
                     "Сверь противоречия, более свежая явная просьба важнее, догадки не факты.\n"
                     + json.dumps(facts, ensure_ascii=False))
    if plan.relevant and (plan.series or behavior_rules.continuation(query)) and not plan.denied and not plan.portrait:
        hints.append("Для связанных кадров зафиксируй внешность, одежду, место, свет, действие и стиль. "
                     "Передай общие признаки в scene, в prompt опиши изменения. Сохраняй порядок выдачи.")
    if _REPROACH.search(query) or plan.feedback:
        if check := review(store, before, query):
            hints.append(check)
        hints.append("Разбери расхождение с просьбой. Сверь правило, объясни, где оно не сработало. "
                     "Назови подтверждённое действие, отдели причину от предположения и предложи одну поправку. "
                     "Не объявляй новое постоянное правило по одной жалобе. О записи говори только после "
                     "подтверждения сохранения.")
    return "\n".join(hints)


# Уроки связываем по сообщениям и результатам, без копий запросов и без новых полномочий.
_TOPIC = {"timer": "таймер", "music": "музыка", "image": "рисунок"}
_STATES = {"ok": "получен результат", "failed": "ошибка выполнения", "accepted": "принято в работу",
           "waiting": "ожидание результата", "partial": "частичный результат"}
_MATCH = "Сохраняй внешность по эталону. Сравни разделы и модель до отправки, отдели видимое от описания."


LOCAL_HOLD = "Остановлено локально до отправки"
MODERATED = "Отказ модерации генератора"


def trail_results(store, chain):
    """Статусы действий только из уже отфильтрованной цепочки. Устные отчёты доказательством не служат."""
    if not chain or not hasattr(store, "_db"):
        return ""
    ids = [step["id"] for step in chain]
    with store._lock:
        rows = store._db.execute(
            "SELECT tool,status,detail FROM tool_attempts LEFT JOIN attempt_info USING(turn,call) "
            "WHERE mid IN (" + ",".join("?" for _ in ids) + ") AND (tool GLOB 'mcp__mod_*' "
            "OR tool IN ('mcp__heather__send_file','mcp__heather__firefox','mcp__heather__remember_behavior')) "
            "ORDER BY mid DESC,updated DESC LIMIT 12", ids).fetchall()
    recent = {}
    for row in rows:
        status = _STATES.get(row["status"], "исход неизвестен")
        if row["detail"] in (LOCAL_HOLD, MODERATED):
            status = row["detail"]
        recent.setdefault(row["tool"], status)
    if not recent:
        return ""
    facts = [f"«{action_names.label(tool, {})}» — {status}" for tool, status in list(recent.items())[:4]]
    return ("Последние результаты по этой цели. " + ". ".join(facts) +
            ". Локальную остановку не приписывай провайдеру. Если результат неизвестен, сначала проверь "
            "статус. Исправляй причину сбоя, сохраняя остальные условия.")


def lessons(store, before, *, topics=(), tool=""):
    if not hasattr(store, "_db"):
        return []
    since = max(time.time() - 7 * 86400, store.get(session_activity.FILTERED_AT_KEY) or 0)
    boundary = store.get(session_activity.FILTERED_MID_KEY) or 0
    rejected = session_activity.rejected_ids(store)
    # Только ближайшая реплика. Не перескакиваем через новую задачу, спорную расшифровку или вложение.
    with store._lock:
        rows = store._db.execute("""
            WITH remarks AS (
                SELECT m.mid, m.topic, m.line, msg.ts, substr(msg.text,1,3200) AS text,
                      (SELECT max(id) FROM messages WHERE role='user' AND id<m.mid) AS previous
                FROM memories m JOIN messages msg ON msg.id=m.mid
                WHERE m.kind='correction' AND m.mid<? AND msg.ts>? AND msg.attachments='[]'
                ORDER BY m.mid DESC LIMIT 80)
            SELECT r.*, t.tool, t.action, t.status, i.detail, i.expected, i.received, i.verification
            FROM remarks r JOIN messages prev ON prev.id=r.previous
            JOIN tool_attempts t ON t.mid=prev.id LEFT JOIN attempt_info i USING(turn,call)
            WHERE prev.id>? AND prev.source IN ('chat','voice','deep') AND prev.attachments='[]'
              AND prev.ts>? AND r.ts-prev.ts BETWEEN 0 AND 14400
              AND t.tool GLOB 'mcp__*' AND (?='' OR t.tool=?)
              AND NOT EXISTS(SELECT 1 FROM owner_jobs j WHERE j.mid IN (r.mid,r.previous)
                             AND status IN ('queued','cancelled','check'))
            ORDER BY r.mid DESC, t.updated DESC LIMIT 180""",
            (before or 2**63-1, since, boundary, since, tool, tool)).fetchall()
    cases, counts, used = {}, Counter(), set()
    for row in rows:
        if row["mid"] in rejected or row["previous"] in rejected or row["mid"] in used:
            continue
        topic = row["topic"]
        if (not tool and topic not in topics) or (topic and topic != _TOPIC.get(row["action"]) and
                ":" + topic not in behavior_rules._keywords(action_names.label(row["tool"], {}))):
            continue
        parts = lines(row["text"])
        if row["line"] >= len(parts):
            continue
        likeness = behavior_rules.likeness_feedback(parts[row["line"]])
        issue = "сходство" if likeness else topic or "выполнение"
        rule = _MATCH if likeness else _RULES.get(topic, "Сверь цель, параметры и подтверждение результата.")
        reason = _STATES.get(row["status"], "исход неизвестен")
        if row["detail"] == LOCAL_HOLD:
            reason = "локальная проверка до отправки"
        elif row["detail"] == MODERATED:
            reason = "подтверждён отказ модерации генератора"
        elif row["expected"]:
            reason += f", запрошено {row['expected']}, получено {row['received']}"
        if likeness:
            note = (row["verification"] or "").split("\n")[-1]
            if note.startswith(("По сравнению с эталоном", "Описание и параметры совпадают с эталоном")):
                reason += ". " + note.rstrip(".")
        key = (row["tool"], issue)
        cases.setdefault(key, (reason, rule))
        counts[key] += 1
        used.add(row["mid"])
    result = []
    for key, (reason, rule) in list(cases.items())[:2]:
        label = action_names.label(key[0], {})
        result.append(f"После действия «{label}» замечаний за неделю — {counts[key]} ({key[1]}). "
                      f"Последний результат — {reason}. Причину по замечанию не додумывай. {rule}")
    return result


def tool_context(store, registry, name, action, spec, mid):
    """Повторная выборка именно для вызываемого инструмента, в том числе при смене плана."""
    label = action_names.label(name, {})
    topic = _TOPIC.get(action, "")
    hints = [_RULES[topic]] if topic else []
    if spec.get("retry") in ("status", "never"):
        hints.append("При неопределённом результате сначала проверь статус. Не повторяй действие вслепую.")
    if spec.get("confirm") == "accepted":
        hints.append("Принятие заявки не означает выполнения.")
    hints.extend(lessons(store, mid, tool=name))
    if registry is not None:
        rated = store.work.low_rated() if hasattr(store, "work") else ()
        hints.append(registry.context(" ".join((label, topic, name.replace("_", " "))), low_rated=rated))
    return "\n".join(h for h in hints if h)[:1000]
