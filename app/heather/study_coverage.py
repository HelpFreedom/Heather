"""Проверка общего источника перед поиском по отдельным объектам."""

from __future__ import annotations

import json
import re
from hashlib import sha256

from . import study_questions, study_topic

MAX_ATTEMPTS = 2
MAX_SCOPES = 16
GROUP = re.compile(
    r"\b(?:сравн\w*|сопостав\w*|нескольк\w*|весь|всех|всем\w*|перечен\w*|набор\w*|вс[её]\s+"
    r"(?:модели|версии|позиции|классы|объекты)|кажд\w*|спис\w*|каталог\w*|календар\w*|"
    r"совместимост\w*|реестр\w*|матриц\w*|across|compare|all|several|every|catalogue|catalog|matrix)\b",
    re.IGNORECASE,
)
CRITERION = (
    "Подтвердить по первоисточнику охват набора, доступность нужных полей и условий, период или версию. "
    "Показать, как получить данные хотя бы для двух позиций одним способом, если состав набора перечислен."
)


def scope(direction: str | None, watchlist: tuple[str, ...], *, market: bool, proposed: bool = False) -> tuple[str, tuple[str, ...]]:
    if not direction:
        return "", ()
    targets = ()
    if market:
        named = tuple(ticker for ticker in watchlist if study_questions.mentions_ticker(direction, ticker))
        targets = named or watchlist
        if len(targets) < 2:
            return "", ()
    elif not (proposed or GROUP.search(direction)):
        return "", ()
    identity = json.dumps([study_topic.normalize(direction), sorted(targets)], ensure_ascii=False)
    return sha256(identity.encode()).hexdigest(), targets


def progress(state: dict, key: str) -> dict:
    return state.get("shared_sources", {}).get(key, {}) if key else {}


def needs_check(state: dict, key: str) -> bool:
    entry = progress(state, key)
    return bool(key and entry.get("status") != "verified" and entry.get("attempts", 0) < MAX_ATTEMPTS)


def is_single(text: str, targets: tuple[str, ...]) -> bool:
    return bool(targets and sum(study_questions.mentions_ticker(text, ticker) for ticker in targets) == 1)


def narrow_url(url: str, targets: tuple[str, ...]) -> bool:
    return bool(targets and sum(bool(re.search(rf"\b{re.escape(ticker)}\b", url, re.IGNORECASE))
                                for ticker in targets) == 1)


def question(direction: str, goal: str, *, retry: bool) -> str:
    subject = f"{direction} · {goal}" if goal and study_topic.normalize(goal) != study_topic.normalize(direction) else direction
    if retry:
        return f"Как проверить охват общего набора данных для темы «{subject[:160]}» по независимому источнику?"
    return f"Где взять общий источник данных для темы «{subject[:168]}» и как проверить его охват?"


def reserve_questions(direction: str, coverage: dict, topic: dict, subject: str) -> list[tuple]:
    """Concrete checks within the same subject when the planner fails to return a question."""
    title = direction[:125]
    if subject and study_topic.normalize(subject) not in study_topic.normalize(title):
        title = f"{subject[:35]} · {title}"
    previous = coverage.get("card_id") or next(
        (check["card"] for check in topic.get("checks", ()) if check.get("result") == "требуется другая проверка"), "")
    checks = [
        ("Какие поля первоисточника позволяют проверить охват по теме",
         "Найти схему полей, ключ объекта и способ отличить пустой ответ от неполной выгрузки."),
        ("Как установить дату обновления и доступный период данных по теме",
         "Подтвердить дату обновления и границы доступного периода по данным или документации источника."),
        ("Как проверить полноту списка и перейти к следующей странице данных по теме",
         "Найти правило пагинации, общий счётчик или независимый способ сверки полноты."),
        ("Какие условия и версии ограничивают применимость найденного способа по теме",
         "Сопоставить ограничения по версии, времени или типу объекта по первоисточнику."),
        ("Как воспроизвести минимальный пример и проверить граничный случай по теме",
         "Найти проверяемый пример и один случай, в котором ожидаемый результат меняется."),
        ("Где найти независимое подтверждение существенного ограничения по теме",
         "Сверить ограничение из предыдущей попытки с независимым источником и указать, что совпало."),
    ] if coverage else [
        ("Где найти воспроизводимый пример для поставленной задачи по теме",
         "Подтвердить шаги примера, исходные условия и наблюдаемый результат."),
        ("Какие условия и версии ограничивают применимость найденного способа по теме",
         "Сопоставить ограничения по версии, времени или типу объекта по первоисточнику."),
        ("Чем различаются два документированных способа решения задачи по теме",
         "Сопоставить два способа при одинаковых условиях и указать критерий выбора."),
        ("Как проверить граничный случай или типичную ошибку по теме",
         "Найти причину ошибки и наблюдение, которое позволяет отличить её от нормальной работы."),
    ]
    return [(f"{prompt} «{title}»?", criterion, previous) for prompt, criterion in checks]


def record(state: dict, pending: dict, card: dict, review: dict) -> None:
    key = pending["coverage_scope"]
    saved = dict(state.get("shared_sources", {}))
    previous = saved.pop(key, {})
    attempts = previous.get("attempts", 0) + 1
    entry = {"attempts": attempts, "status": "limited" if attempts >= MAX_ATTEMPTS else "retry",
             "finding": card.get("finding", ""), "limit": card.get("caveat", ""), "card_id": card["id"],
             "query_attempted": pending.get("source_query", ""), "url_attempted": pending.get("source_url", "")}
    if review and study_topic.is_claim(card):
        entry.update(status="verified", source=card["source"], coverage=review["scope"])
    saved[key] = entry
    state["shared_sources"] = dict(list(saved.items())[-MAX_SCOPES:])
