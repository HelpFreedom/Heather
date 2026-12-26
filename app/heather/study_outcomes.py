"""Различение явного результата и предположения о применении урока."""

import re


REPLY_WINDOW = 20 * 60
EXPLICIT_SUCCESS = re.compile(
    r"(?:да[, ]+)?(?:вс[её] )?(?:сработало|заработало|получилось|тест прош[её]л)[.!]?", re.I,
)
EXPLICIT_ERROR = re.compile(
    r"(?:нет[, ]+)?(?:не сработало|не заработало|не получилось|ошибка повторилась|тест не прош[её]л)[.!]?", re.I,
)


def reply_outcome(text: str) -> str | None:
    phrase = " ".join(text.split())
    if len(phrase) <= 50:
        if EXPLICIT_SUCCESS.fullmatch(phrase):
            return "success"
        if EXPLICIT_ERROR.fullmatch(phrase):
            return "error"
    return None
