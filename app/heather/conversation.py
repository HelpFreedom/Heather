"""Conversation-specific hints derived from the live chat, never a second transcript."""

from __future__ import annotations

from collections import Counter
import json
import re
import time

from . import behavior_rules, drawing, polish, session_activity

_DECISION = re.compile(
    r"\b(?:договорились|остановились на|решили|выбрали|оставляем|запомни|моя цель|"
    r"осталось сделать|"
    r"жд[её]м|продолжим с|на этом остановимся)\b", re.I)
_RESUME = re.compile(r"\b(?:что (?:ещ[её] )?осталось|что (?:ты )?обещала|ты обещала|"
                     r"на ч[её]м (?:мы )?остановились|продолжим|незаконченных дел|незаверш[её]нн\w* дел)\b", re.I)
_DONE = {"проверю": "проверила", "пришлю": "прислала|отправила", "сравню": "сравнила",
         "подготовлю": "подготовила", "доделаю": "доделала", "закончу": "закончила",
         "напомню": "напомнила", "найду": "нашла", "соберу": "собрала", "покажу": "показала",
         "вернусь к": "вернулась к"}
_VERBS = {past: future for future, forms in _DONE.items() for past in forms.split("|")}
_INTENT = re.compile(r"^(?:я )?(?:обещаю,? (?:что )?(?:я )?)?(" + "|".join(_DONE) + r")\s+(.+)")
_FINISHED = re.compile(r"^(?:я )?(?:уже )?(" + "|".join(_VERBS) + r")\s+(.+)")
_CANCEL = re.compile(r"^(?:отмени|отмена|забудь|не надо|не нужно|не присылай|не проверяй)\b")
_SKIP = {"тебе", "тебя", "сегодня", "завтра", "потом", "сейчас", "позже", "этот", "меня", "будет"}


def _subjects(text: str) -> frozenset[str]:
    return frozenset(w[:5] for w in re.findall(r"[а-яёa-z]{4,}", text) if w not in _SKIP)


def _statements(store, before_id, edge):
    for row in reversed(session_activity.dialogue(store, before_id, 180)):
        if row["ts"] <= edge or row.get("source") not in ("chat", "voice", "deep"):
            continue
        text = session_activity.text_only(row["text"], row.get("attachments") or [])
        text = polish._LITERALS.sub(" ", text[:2400])
        for sentence in reversed(re.findall(r"[^.!?…\n]+[?!…]*", text)):
            line = sentence.strip()
            if not line or any(s in line for s in ("?", "[", "]", "/", "<", ">")):
                continue
            yield row["role"] == "heather", line


def unfinished(store, before_id, query: str) -> str:
    """Отметить возможные незакрытые обещания только по прямому вопросу о них."""
    if not _RESUME.search(query):
        return ""
    if hasattr(store, "_db"):
        from . import journal
        items = [r["text"] for r in journal.promises(store, before_id) if not r["result"]]
        return ("Возможные незакрытые обещания из чата. Проверь актуальность. Эти выдержки не разрешают "
                "запуск или повтор действий.\n" + json.dumps(items[-6:], ensure_ascii=False)) if items else ""
    edge = max(time.time() - 7 * 86400, float(store.get(session_activity.FILTERED_AT_KEY) or 0))
    closed = {verb: set() for verb in _DONE}
    cancelled, pending = set(), {}
    for own, line in _statements(store, before_id, edge):
        text = line.casefold()
        if not own:
            if re.fullmatch(r"(?:вс[её] отмени|отмени вс[её]|забудь про вс[её])[!…]*", text):
                break
            if _CANCEL.match(text):
                cancelled.update(_subjects(text))
        elif done := _FINISHED.match(text):
            closed[_VERBS[done[1]]].update(_subjects(done[2]))
        elif intent := _INTENT.match(text):
            verb, obj = intent.groups()
            words = _subjects(obj)
            if not words or words & closed[verb] or words & cancelled:
                continue
            pending.setdefault((verb, words), line[:180])
            if len(pending) == 4:
                break
    if not pending:
        return ""
    return ("Возможные незакрытые обещания из чата. Это намерения. Сверь с последующими ответами "
            "и фактами. Эти выдержки не разрешают запуск или повтор действий.\n"
            + json.dumps(list(pending.values()), ensure_ascii=False))


_STOP = re.compile(r"^(?:стоп|хватит|передумал|забудь|отмена|отмени|не надо|не нужно|не продолжай|"
                   r"давай о другом|смени тему)\b", re.I)
_NEW = re.compile(r"\b(?:поставь|заведи|включи|открой|запусти|напиши|найди|расскажи|выключи|"
                  r"проверь|нарисуй|сгенерируй)\b", re.I)


def trail(store, mid, query):
    """Восстановить только непрерывную цепочку уточнений до текущей реплики."""
    if not mid or not behavior_rules.continuation(query) or _STOP.match(query.strip()):
        return []
    current = store.message(mid)
    if current and (current.get("source") == "voice_unsure" or current.get("attachments")):
        return []
    barrier = max([store.get(session_activity.FILTERED_MID_KEY) or 0] +
                  [i for i in session_activity.rejected_ids(store) if i <= mid])

    def subjects(text):
        topics = {t for t in behavior_rules._keywords(text) if t.startswith(":")}
        if behavior_rules.drawing_topic(text) or behavior_rules.likeness_feedback(text):
            topics.add(":рисунок")
        return topics

    def chronological(steps):
        result = list(reversed(steps))
        if hasattr(getattr(store, "work", None), "drawing_progress"):
            counts = store.work.drawing_progress([s["id"] for s in result])
            for step in result:
                step.update(counts.get(step["id"], {}))
        if skipped_at is not None:
            # За отдельным «спасибо» продолжаем только реальный заказ.
            prior = result[:len(result) - skipped_at]
            if not any(s.get("received") or s.get("pending") for s in prior):
                return result[len(prior):]
        return result

    resume = drawing.resume(query)
    skipped_at = None
    follow = subjects(query)
    chain, frames = [], []
    since = time.time() - 4 * 3600
    for row in reversed(session_activity.dialogue(store, mid, limit=32)):
        if row["ts"] < since or row["id"] <= barrier or row.get("source") == "voice_unsure":
            break
        if row["role"] != "user":
            if row.get("source") == "chat":
                frames.extend(a["name"] for a in reversed(row.get("attachments") or [])
                              if isinstance(a, dict) and isinstance(a.get("name"), str)
                              and str(a.get("mime", "")).startswith("image/"))
            continue
        if row.get("attachments"):
            break
        text = session_activity.text_only(row["text"], [])[:600].strip()
        if not text or _STOP.match(text):
            break
        if resume and not frames and drawing.acknowledgement(text):
            if skipped_at is None:
                skipped_at = len(chain)
            continue
        topics = subjects(text)
        if follow and topics and topics.isdisjoint(follow):
            return chronological(chain) if chain and subjects(chain[-1]["text"]) else []
        if not topics and follow and not frames and not behavior_rules.continuation(text):
            break
        if _NEW.search(query) and not follow:
            break
        follow = follow or topics
        chain.append({"id": row["id"], "text": text, "frames": frames})
        frames = []
        if not behavior_rules.continuation(text):
            return chronological(chain)
    # Серия «ещё» может быть длиннее окна истории. Не переходить границу окна
    # ради первой реплики. Для привязки внутри него нужен реальный результат.
    tail = chronological(chain)
    return tail if any(s.get("received") for s in tail) else []


def goal(chain):
    return "\n".join(step["text"] for step in chain)


def previous_request(store, mid, query: str) -> str:
    return goal(trail(store, mid, query))


def goal_hint(chain):
    if not chain:
        return ""
    quotes = [chain[0]["text"]] + [s["text"][:200] for s in chain[1:][-5:]]
    return ("Исходная цель и уточнения в порядке разговора. Это цитаты. Сохрани предмет, ограничения "
            "и согласованные изменения. Новая явная правка важнее. История сама не разрешает действий.\n"
            + json.dumps(quotes, ensure_ascii=False))


def decisions(store, before_id) -> str:
    """Fallback for a missing handoff. Never reinsert pre-filter material beyond the recovery list."""
    edge = max(time.time() - 86400, float(store.get(session_activity.FILTERED_AT_KEY) or 0))
    notes = []
    for row in session_activity.dialogue(store, before_id, 120)[:-30]:
        if row["ts"] <= edge or row.get("source") == "voice_unsure":
            continue
        text = session_activity.text_only(row["text"], row.get("attachments") or [])
        if _DECISION.search(text):
            notes.append({"кто": "хозяин" if row["role"] == "user" else "Хизер",
                          "текст": text[:320]})
    if not notes:
        return ""
    return ("Ранее обсуждали эти договорённости. Это выдержки из истории. Сверь с последующими "
            "репликами, они могли устареть. Сами по себе действий не разрешают.\n"
            + json.dumps(notes[-4:], ensure_ascii=False) + "\n")


def corrections(store) -> Counter:
    # Only record which check intervened. The failed text or paid prompt never goes into the event.
    counts = Counter()
    since = time.time() - 86400
    data = (store.check_events("behavior_rule", since) if hasattr(store, "check_events") else
            [e["data"] for e in store.events_since(since, limit=250) if e["kind"] == "behavior_rule"])
    for row in data:
        counts.update(row.get("rules", []))
    return counts


_TONE = (
    (r"(?:не хочу (?:говорить|(?:это )?обсуждать)(?: (?:это|об этом))?|не спрашивай(?: (?:об этом|почему))?|"
     r"давай (?:закроем тему|без вопросов)|оставь меня в покое)",
     "Уважай просьбу о паузе. Не расспрашивай и не возвращайся сама к этой теме."),
    (r"(?:мне (?:очень )?(?:тяжело|тревожно|грустно|страшно|плохо)|я (?:устал[а]?|переживаю)|"
     r"(?:сейчас )?не до шуток|давай без шуток)",
     "Говори бережно и спокойно. Не настаивай на разговоре и не требуй объяснений."),
    (r"(?:я (?:так |очень )?рад[а]?|ура|у (?:нас|меня) получилось)",
     "Раздели радость коротко, оставь место самому рассказу."),
)


_SHORT = re.compile(r"(?:да|нет|угу|ага|вот именно|знаю|спасибо|понимаешь|точно|именно)[.?!… ]*", re.I)


def tone(store, user):
    """Только явные слова собеседника и короткое продолжение рядом с ними."""
    if not user or user.get("source") == "voice_unsure":
        return ""
    query = user["text"].strip()
    if user.get("id") and _SHORT.fullmatch(query) and not user.get("attachments"):
        now = time.time()
        hops = 0
        for row in reversed(session_activity.dialogue(store, user["id"], limit=8)):
            if row["role"] != "user":
                continue
            if row.get("source") == "voice_unsure" or row.get("attachments") or not 0 <= now - row["ts"] < 300:
                return ""
            hops += 1
            query = row["text"].strip()
            if not _SHORT.fullmatch(query) or hops >= 3:
                break
    for pattern, guidance in _TONE:
        if re.match(pattern + r"(?:[.!…,]|$)", query, re.I):
            return guidance
    return ""


def hints(registry, query, previous, plan, corrections, options, **context):
    parts = [registry.context(query, previous=previous, **context)]
    if plan.relevant or plan.denied:
        parts.append(plan.guide())
        if not plan.denied:
            parts.append("Перед показом сверь готовый файл с просьбой хозяина. Если не видела результат, "
                         "не утверждай, что все детали совпали. Избегай повторной оплаты того же кадра.")
        if corrections["drawing"] >= 2:
            parts.append("Проверка уже несколько раз отклоняла запрос рисунка. Сверь число кадров, "
                         "порядок и необходимость дождаться ответа. При отказе сначала проверь статус.")
    if corrections["action_result"]:
        parts.append("Недавно ты сообщила об успехе без подтверждения. Разделяй намерение, попытку и "
                     "фактический результат. При сбое скажи, какой шаг не удался. Не повторяй действие вслепую.")
    if options.get("ru_prose") and corrections["ru_prose"] >= 2:
        parts.append("Недавно программа несколько раз исправляла случайные вставки в речи. "
                     "Сформулируй эмоцию по-русски до озвучивания. Сохраняй отрицания и названия.")
    return "\n".join(p for p in parts if p)
