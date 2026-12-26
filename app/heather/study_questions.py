"""Темы, признаки и проверки для исследований по заданию владельца."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

from . import config, recall
from .memory_engine.search import term_forms, words


CRITERION = ("Найди публичный первоисточник и один воспроизводимый пример. "
             "Запиши, какое наблюдение подтвердит вывод и где он перестаёт применяться.")


@dataclass(frozen=True)
class Focus:
    title: str
    purpose: str
    anchors: str
    questions: tuple[str, ...]

    def matches(self, text: str) -> bool:
        return bool(re.search(self.anchors, text.casefold().replace("ё", "е")))


FOCUSES = {
    "images": Focus("Генерация изображений", "точнее получать нужный кадр и реже его переделывать",
                    r"seedream|\bflux\b|image.gen|\binpaint\w*|img2img|генераци\w* (?:изображен|кадр)|редактировани\w* изображен",
                    ("Как в Seedream менять одну деталь кадра и сохранять композицию?",
                     "Как в Seedream проверить, сохраняет ли правка внешность персонажа?")),
    "memory": Focus("Память Хизер", "быстрее находить наши заметки и реже подставлять лишнее",
                    r"памят[ьи]|воспоминан|поиск\w* (?:по заметк|хизер)|лексическ\w* поиск|перефраз|\b(?:recall|retrieval|rrf)\b",
                    ("Как проверить, находит ли поиск по заметкам нужную запись при перефразировании?",
                     "Как настроить поиск по заметкам, чтобы он пропускал запросы без ответа?")),
    "voice": Focus("Голос и распознавание речи", "реже терять слова в голосовом разговоре",
                   r"whisper|распознаван\w* реч|голосов\w* (?:чат|реплик|разговор)|диктовк",
                   ("Как в Whisper уменьшить пропуски первых слов в коротких русских репликах?",
                    "Как проверить, что настройки Whisper сокращают задержку ответа в голосовом чате?")),
    "research": Focus("Источники и видео", "проверять источники и находить нужный момент в видео",
                      r"deep.research|субтитр|видеоисточник|первоисточник\w* в сводк|проверк\w* источни|\b(?:youtube|yt-dlp)\b",
                      ("Как сверять автоматически созданные субтитры с речью в коротких фрагментах?",
                       "Как при проверке источников отличать несколько пересказов от независимых подтверждений?")),
    "autorun": Focus("Авторежим Хизер", "надёжно продолжать задачи после ожидания и перезапуска",
                     r"авторежим|планировщик\w* фоновых задач|возобновлен\w* поиска",
                     ("Как авторежиму подхватить готовый поиск после перезапуска без повторного заказа?",
                      "Как отличить ожидание внешнего поиска от зависшей задачи в авторежиме?")),
    "datasets": Focus("Проверка полноты наборов данных", "получать пригодный для работы набор и видеть конкретные пропуски",
                      r"выгрузк|пагинаци|каталог\w* (?:верси|комплектующ|данных)|набор\w* данных|"
                      r"(?:пропущен\w*|полнот\w*) (?:строк|позици)|строк\w* каталог|"
                      r"(?:верси|комплектующ)\w*(?: \w+){0,3} каталог",
                      ("Как проверить полноту выгрузки и найти пропущенные позиции?",
                       "Как проверить пагинацию каталога и отличить пустое значение от отсутствующей строки?")),
    "verification": Focus("Проверка результата задачи", "замечать расхождения до выдачи результата",
                          r"критери\w* при[её]мки|проверк\w* результата задач|контрольн\w* сверк",
                          ("Как проверить результат задачи по критерию приёмки на контрольном примере?",
                           "Как провести контрольную сверку результата задачи при неполных исходных данных?")),
}

PERIOD_LABEL = re.compile(r"\b(?:[12]\d{3}\s+год\w*|(?:верси\w*|version|release)\s+v?\d+(?:\.\d+)+)\b",
                          re.IGNORECASE)
MARKET_TOPIC = re.compile(r"\b(?:акци(?:я|й|и|ями|ям|ях|ю|ей)|дивиденд\w*|эмитент\w*|м[оа]сбирж\w*|"
                          r"фондов\w* рын\w*|ценн\w* бумаг\w*)\b", re.IGNORECASE)
TICKER = re.compile(r"[A-Z][A-Z0-9._-]{1,15}")
PARKED_WORK = re.compile(r"^(?:\*\*)?(?:парковка|архив|пауза|закрыто|отложено|жд[её]м его)\b", re.IGNORECASE)
DIVIDEND_GOAL = "Разобраться в дивидендных решениях и проверять их по первоисточникам."
REPORT_GOAL = "Проверять раскрытые показатели и условия их сопоставимости."
MARKET_DEFAULT_GOAL = "Проверить, как сопоставлять опубликованные показатели конкретной бумаги."
MARKET_GOALS = {
    DIVIDEND_GOAL: r"дивиденд|реестр|гэп|выплат",
    REPORT_GOAL: r"отч[её]т|мсфо|ifrs|выручк|прибыл|марж|долг|денежн|показател",
}


@dataclass(frozen=True)
class WorkAnchor:
    focus: str
    terms: str
    goal: str
    reserve: str = ""

    def matches(self, text: str) -> bool:
        return bool(re.search(self.terms, text.casefold().replace("ё", "е")))


WORK_ANCHORS = {
    "dataset_coverage": WorkAnchor("datasets", r"полнот|пропу(?:ск|щ)|пагинаци|охват|недостающ",
                                   "Сопоставить ожидаемые позиции с фактически полученными и вернуть конкретные пробелы."),
    "image_text": WorkAnchor("images", r"кириллиц|надпис|шрифт|\bбукв\w*|текст\w* на (?:карточк|изображен|кадр)",
                            "Проверять точность кириллической надписи при генерации и правке кадра.",
                            "Как в {subject} проверить, сохраняется ли точная кириллица после правки кадра?"),
    "image_identity": WorkAnchor("images", r"\bлиц\w*|внешност|персонаж|идентичност",
                                "Сохранять внешность персонажа при правке кадра.",
                                "Как в {subject} сравнить внешность персонажа до и после правки кадра?"),
    "image_pose": WorkAnchor("images", r"\b(?:пальц|кист|поз[ауые]|жест)\w*",
                            "Точнее задавать позу и положение рук при генерации изображений."),
    "voice_latency": WorkAnchor("voice", r"задержк|коротк\w* реплик|перв\w* слов|скорост",
                               "Проверить задержку и пропуски первых слов в коротких репликах."),
    "memory_precision": WorkAnchor("memory", r"лишн\w* (?:воспоминан|запис|замет)|релевант|точност|перефраз|ранжирован",
                                   "Проверить точность выдачи памяти на русскоязычных запросах."),
    "video_sources": WorkAnchor("research", r"субтитр|таймкод|транскрип|youtube|yt-dlp",
                                "Проверять ответы по субтитрам и точным моментам ролика."),
    "autorun_continuity": WorkAnchor("autorun", r"перезапуск|восстанов|завис|\bпауз|цикл|повтор|очеред",
                                     "Продолжать фоновую задачу после ожидания или перезапуска."),
}
WORK_PRODUCTS = {
    "images": {"seedream": "Seedream", "flux": "FLUX"},
    "voice": {"whisper": "Whisper"},
    "research": {"youtube": "YouTube", "yt-dlp": "yt-dlp"},
}


def active_work() -> list[str]:
    rows = []
    for filename, heading in (("now.md", "## Ожидания"), ("open.md", "## В работе")):
        try:
            with (config.MEMORY / filename).open(encoding="utf-8") as document:
                text = document.read(6000)
        except (OSError, UnicodeError):
            continue
        section = ("\n" + text).partition(f"\n{heading}\n")[2]
        rows.extend(row[2:] for row in section.split("\n## ", 1)[0].splitlines()
                    if row.startswith("- ") and not PARKED_WORK.match(row[2:]))
    return rows


def active_anchor(focus: str, rows: list[str], direction: str = "") -> tuple[str, str]:
    category = FOCUSES.get(focus)
    products = WORK_PRODUCTS.get(focus, {})
    wanted = next((products[word] for word in words(direction) if word in products), "")
    fallback = wanted
    if category:
        for row in rows:
            if not category.matches(row):
                continue
            names = [products[word] for word in words(row) if word in products]
            if wanted and names and wanted not in names:
                continue
            subject = wanted or next(iter(names), "")
            fallback = fallback or subject
            for key, anchor in WORK_ANCHORS.items():
                if anchor.focus == focus and anchor.matches(row):
                    return key, subject
    return "", fallback


def market_direction(direction: str) -> bool:
    return bool(MARKET_TOPIC.search(direction or ""))


def market_tickers() -> tuple[str, ...]:
    try:
        path = config.MODULES / "moex-data" / "config.json"
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ()
    tickers = data.get("tickers") if isinstance(data, dict) else None
    if not isinstance(tickers, list):
        return ()
    cleaned = (item.strip().upper() for item in tickers if isinstance(item, str))
    return tuple(dict.fromkeys(ticker for ticker in cleaned if TICKER.fullmatch(ticker)))[:40]


def mentions_ticker(text: str, ticker: str) -> bool:
    return bool(re.search(rf"(?<![\w.-]){re.escape(ticker)}(?![\w-]|\.[\w])",
                          text, re.IGNORECASE))


def _market_focus(direction: str) -> str:
    rest = MARKET_TOPIC.sub("", PERIOD_LABEL.sub("", direction))
    qualifiers = {"наш", "наша", "наши", "наших", "мой", "мои", "моих", "свои", "своих",
                  "российские", "российских"}
    return " ".join(word for word in words(rest) if word not in qualifiers
                    and len(word) >= 3 and not word.isdecimal())


def market_direction_goal(direction: str) -> str:
    known = next((label for label, expression in MARKET_GOALS.items()
                  if re.search(expression, direction, re.IGNORECASE)), "")
    return known or (direction if _market_focus(direction) else "")


def market_goal_matches(question: str, goal: str) -> bool:
    if not goal or goal == MARKET_DEFAULT_GOAL:
        return True
    if expression := MARKET_GOALS.get(goal):
        return bool(re.search(expression, question, re.IGNORECASE))
    return shares_direction_terms(_market_focus(goal), question)


def market_anchor(direction: str, tickers: tuple[str, ...], rows: list[str], previous: list[dict]) -> tuple[str, str]:
    named = [ticker for ticker in tickers if mentions_ticker(direction, ticker)]
    active = {ticker: next((row for row in rows if mentions_ticker(row, ticker)), "") for ticker in tickers}
    candidates = named or [ticker for ticker in tickers if active[ticker]] or list(tickers)
    if not candidates:
        return "", ""
    ticker = min(candidates, key=lambda name: sum(mentions_ticker(card["question"], name) for card in previous))
    goal = market_direction_goal(direction) or next(
        (label for label, expression in MARKET_GOALS.items()
         if re.search(expression, active[ticker], re.IGNORECASE)), MARKET_DEFAULT_GOAL)
    return ticker, goal


def market_reserve(ticker: str, goal: str, period: str) -> tuple[str, ...]:
    if goal == DIVIDEND_GOAL:
        questions = (f"Как для акций {ticker} сверить дивидендные решения у эмитента и Мосбиржи{period}?",
                     f"Где для акций {ticker} проверить отдельно даты решений и закрытия реестра{period}?")
    elif goal and goal not in (MARKET_DEFAULT_GOAL, REPORT_GOAL):
        questions = (f"Какие открытые данные по акциям {ticker}{period} нужны для проверки темы "
                     f"«{goal[:100]}»?",)
    else:
        questions = (f"Как для акций {ticker} сопоставить опубликованные отчёты эмитента{period}?",
                     f"Где для акций {ticker} проверить даты и корректировки показателей в отчётах{period}?")
    return questions


def market_matches(question: str, ticker: str, goal: str = "") -> bool:
    return mentions_ticker(question, ticker) and market_goal_matches(question, goal)


def focus_of(text: str) -> str:
    return next((key for key, focus in FOCUSES.items() if focus.matches(text)), "")


def shares_direction_terms(direction: str, question: str) -> bool:
    # Планировщик сравнивает тему со всем вопросом, даже если она названа ближе к концу.
    direction = PERIOD_LABEL.sub("", direction)
    # Short standalone subjects (Go, R, C++, ИИ) can disappear from both stem indexes.
    short = direction.strip()
    if re.fullmatch(r"[A-Za-zА-Яа-яЁё][\w+#.-]{0,3}", short) and short.casefold() not in recall.STOP:
        if re.search(r"(?<![\w+#])" + re.escape(short) + r"(?![\w+#])", question, re.I):
            return True
    topic = {word for word in words(direction) if len(word) >= 3 and any(letter.isalpha() for letter in word)}
    candidate = set(words(question))
    forms = term_forms(topic | candidate)
    if {forms[word] for word in topic if word in forms} & {forms[word] for word in candidate if word in forms}:
        return True
    # Старое приближение остаётся запасным, если системный стеммер недоступен.
    left = {term for term in recall.stems(direction, limit=None) if not term.isdecimal()}
    return bool(left.intersection(recall.stems(question, limit=None)))


def excluded_subject(subjects: list[str], question: str) -> bool:
    """Все содержательные слова отложенной темы должны встретиться в вопросе."""
    if not subjects:
        return False
    query = set(words(question))
    phrases = [set(words(subject)) for subject in subjects]
    forms = term_forms(query.union(*phrases))
    present = {forms[word] for word in query if word in forms}

    def without_fleeting_vowel(stem):
        # Русская беглая гласная перед конечной согласной: чехол / чехлы.
        return re.sub(r"(?<=[бвгджзклмнпрстфхцчшщ])[ое](?=[бвгджзклмнпрстфхцчшщ]$)", "", stem)

    reduced = {without_fleeting_vowel(stem) for stem in present if len(stem) >= 5}
    for phrase in phrases:
        terms = {forms[word] for word in phrase if word in forms}
        if terms and all(term in present or term in reduced or
                         len(term) >= 5 and without_fleeting_vowel(term) in present for term in terms):
            return True
    return False


def conflicting_horizon(direction: str, question: str) -> bool:
    patterns = (r"внутри\s*дн(?:ев|я)|\bintraday\b", r"внутри\s*недел|\bintraweek\b")
    asked = {p for p in patterns if re.search(p, direction, re.I)}
    proposed = {p for p in patterns if re.search(p, question, re.I)}
    return bool(asked and proposed and not asked.intersection(proposed))


def is_search_question(text: str) -> bool:
    return bool(re.match(r"^(?:(?:(?:на|по|при|в|с|из|для|от)\s+)?как(?:ой|ая|ое|ие|ую|ого|ому|ом|им|их|ими)?|"
                         r"что|где|когда|почему|зачем|чем|насколько|сколько|есть ли|можно ли|"
                         r"в чем|от чего|[а-я-]{2,30}\s+ли|which|what|how|whether)\b",
                         text.strip().casefold().replace("ё", "е")))


def question_key(text: str) -> str:
    words = re.findall(r"[a-zа-я0-9]+", text.lower().replace("ё", "е"))
    return " ".join(sorted(set(words)))


def similar_question(first: str, second: str) -> bool:
    """Conservative comparison for different phrasings of the same question."""
    if question_key(first) == question_key(second):
        return True
    scope = r"\b(?:v?\d+(?:\.\d+)*|[a-z]+[a-z\d.-]*)\b"
    if set(re.findall(scope, first.casefold())) != set(re.findall(scope, second.casefold())):
        return False
    # Порядковые номера задают разные контрольные точки даже без цифр.
    ordinal = (r"\b(перв|втор|трет|четверт|пят|шест|седьм|восьм|девят|десят)"
               r"(?:ый|ая|ое|ой|ую|ого|ому|ым|ом|ые|ых|ыми|ий|ья|ье|ьей|ью|ьего|ьему|ьим|ьем|ьи|ьих|ьими)\b")
    if set(re.findall(ordinal, first.casefold().replace("ё", "е"))) != set(re.findall(ordinal, second.casefold().replace("ё", "е"))):
        return False
    # В близких вопросах не переставляем смысл «с» и «без» или направление эффекта.
    polarity = r"\b(?:не|без|больше|меньше|увелич\w*|уменьш\w*)\b"
    if set(re.findall(polarity, first.casefold())) != set(re.findall(polarity, second.casefold())):
        return False
    procedural = r"\b(?:провер\w*|оцен\w*|определ\w*|воспроизв\w*|сравн\w*)\b"
    left, right = (set(recall.stems(re.sub(procedural, "", question.casefold())))
                   for question in (first, second))
    common = left & right
    return len(common) >= 4 and len(common) * 5 >= len(left | right) * 4


def evidence_checks(subject: str):
    """Different evidence tasks for the same subject, with a verifiable stopping condition."""
    for prompt, criterion in (
        ("Как воспроизвести проверку", "Указать исходные условия, выполнить проверку и сопоставить наблюдение с ожидаемым результатом."),
        ("Какой контрпример ограничивает вывод по вопросу", "Проверить пример, где вывод может нарушаться, и зафиксировать наблюдаемую границу."),
        ("Какие независимые данные подтверждают вывод по вопросу", "Сопоставить два независимых наблюдения и указать расхождения и их основания."),
        ("Какая исходная предпосылка сильнее всего меняет результат проверки", "Изменить одно условие, сохранить остальные и измерить различие."),
    ):
        question = f"{prompt} «{subject}»?"
        if len(question) <= 240:
            yield question, criterion
