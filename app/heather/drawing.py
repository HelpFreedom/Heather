"""Число отдельных результатов, независимо от порядка и размера одного вызова."""

from __future__ import annotations

import re
from typing import NamedTuple


class Size(NamedTuple):
    minimum: int
    maximum: int
    either: bool = False

    def allows(self, count):
        if self.either:
            return count in (self.minimum, self.maximum)
        return self.minimum <= count <= self.maximum

    def describe(self):
        if self.minimum == self.maximum:
            return f"Нужно ровно {self.maximum} отдельных изображений."
        if self.either:
            return f"Выбери одно из двух количеств — {self.minimum} или {self.maximum} отдельных изображений."
        return f"Выбери сама от {self.minimum} до {self.maximum} отдельных изображений по смыслу просьбы."


ONE = Size(1, 1)
BATCH = 8
SERIES = Size(2, BATCH)

_NUMBERS = (
    (), ("один", "одна", "одну", "одно", "одной", "одного"),
    ("две", "два", "пара", "пару", "парочку", "двух", "оба", "обе", "обоих", "обеих"), ("три", "трех"), ("четыре", "четырех"),
    ("пять", "пяти"), ("шесть", "шести"), ("семь", "семи"), ("восемь", "восьми"),
    ("девять", "девяти"), ("десять", "десяти"),
    ("одиннадцать",), ("двенадцать",), ("тринадцать",), ("четырнадцать",), ("пятнадцать",),
    ("шестнадцать",), ("семнадцать",), ("восемнадцать",), ("девятнадцать",), ("двадцать",),
)
_VALUE = {word: n for n, words in enumerate(_NUMBERS) for word in words}
_NUM = r"(?:[1-9]\d?|" + "|".join(_VALUE) + r")"
# Не принимать пропорции, части десятичных чисел и номера в именах файлов за количество.
_AMOUNT = (rf"(?<![\w:/])(?<!\d[,.])(?:от )?(?P<low>{_NUM})"
           rf"(?:\s*(?P<join>[-–—]|до|или)\s*(?P<high>{_NUM}))?\b")
_ADJ = (r"(?:(?:(?:очень|совсем|совершенно|слегка|абсолютно) )?"
        r"[а-я-]+(?:ых|их|ие|ые|ой|ую|юю|ый|ий|ое|ее|ая|яя) ){0,4}")
_UNIT = (r"(?:картин(?:к\w*|ок|[аыу])|изображени[еяй]|кадр(?:а|ы|ов|ах)?|вариант(?:а|ы|ов)?|"
         r"фото(?:графи[ияюй]|к[иаеу])?|фоток|сним(?:ок|к[аи]|ков)|селфи|рисун(?:ок|к[аи]|ков)|"
         r"иллюстраци[ияюй]|портрет\w*|арт(?:а|ы|ов)?|эскиз\w*|облож(?:к[аиу]|ек)|аватар\w*|"
         r"плакат\w*|постер\w*|открыт(?:к[аиу]|ок)|коллаж\w*|сетк[аиу]|грид\w*|рендер\w*|стикер\w*)")
_VIEW = r"(?:ракурс\w*|поз(?:ы|ах)?|образ(?:а|ов|ы|ах)|стил(?:я|ей|и|ях)|локаци[ияй]\w*)"
_COUNT = re.compile(_AMOUNT + " " + _ADJ + rf"(?P<unit>{_UNIT}|{_VIEW}|штук[иа]?|шт)\b")
_TAIL = re.compile(rf"\b(?:еще(?: сразу)?|остальн\w*|давай|сделай|повтори|следующ\w*|нужно|лучше|только|а|нет|штуки?) "
                   + _AMOUNT + r"(?=$|[,!…)]|\.(?!\d)| (?:так(?:их|ие) же|по одн(?:ой|ому)|пожалуйста|но|сразу|потемнее|посветлее|в|на|с|для|только)\b)")
# После «с этой картинки» и «для обложки» родительный падеж выглядит как множественное число.
_REFERENCE = re.compile(r"\b(?:с|из|по|у|от|для|вместо|после|примеру|образцу|основе|стиле|фоне|мотивам|"
                        r"референс\w*|этой|одной|первой|второй|последней|моей|твоей|такой|"
                        r"фон|цвет|стиль|формат|края|размер|часть|копию|версию|вариант|качество|"
                        r"разрешение|обработку|описание|подпись|половину|настроение|центр|внутри) $")
_PLURAL = re.compile(r"\b(?:варианты|картинки|изображения|кадры|иллюстрации|эскизы|портреты|постеры|"
                     r"обложки|открытки|фотки|фоток|фотографии|снимки|рисунки|арты|аватарки|рендеры|стикеры)\b")
_SERIES = re.compile(r"\b(?:сери[яю]|пачк[ау]|пачкой|подборк[ау]|фотосесси[яю]|фотосет|несколько)\b")
_DIFFERENT = re.compile(r"\b(?:разн(?:ые|ых)|други[ех]|нескольк(?:их|о)|различн(?:ые|ых)) "
                        + _ADJ + rf"(?:{_VIEW}|{_UNIT})\b|\b(?:с разных сторон|с разных углов)\b")
_FRAME = re.compile(r"\b(?:в (?:одном|1) (?:кадре|файле|изображении)|(?:на|в) (?:одной|одном|1) "
                    r"(?:картинке|фото|снимке|изображении|рисунке|листе|полотне)|одним (?:кадром|файлом)|"
                    r"в одн(?:у|о|ин)(?=$|[.,!?)])|коллаж(?:ем)?|сетк[ау]|грид|триптих|диптих)\b")
_SINGLE = re.compile(r"\b(?:без (?:серии|вариантов|пачки)|не (?:надо |нужн[ао] )?(?:сери[яю]|пачку)|"
                     r"(?:только|всего|ровно|именно|лучше|а|еще) (?:одну|один|одно|1)"
                     r"(?=[, .!…)]*(?:$|из\b|на пробу|для начала|пока\b|вместо\b))|"
                     r"(?:один|одну|одно|1) (?:из|на пробу|для начала)|(?:один|одну|одно|1),? а не )\b")
_COURTESY = r"(?:спасибо|благодарю|хорошо|отлично|ок)"
_MORE = re.compile(rf"^(?:(?:{_COURTESY}|ну|да|тогда|а|и|давай|теперь|сделай|покажи|пришли|пожалуйста|хочу)[,.! ]+)*"
                   r"(?:еще(?! раз)|дальше|продолж(?:ай|и|им)|остальн\w*|оставши\w*|доделай|"
                   r"столько же|повтори серию|такую же серию)\b")
_CHANGE = re.compile(r"\b(?:замени|исправь|переделай|измени|поменяй|следующ(?:ий|ую|ее)|"
                     r"(?:перв|втор|трет|четверт)\w*|друг(?:ой|ую|ое)|так(?:ой|ую|ое) же)\b")
_EXTRA = re.compile(r"^(?:(?:ну|да|тогда|а|и|давай|теперь|сделай|покажи|пришли|пожалуйста|"
                    r"попробуй|пробуй|хочу|нужно|лучше|нет|только)[, ]+)*"
                    rf"(?:несколько|серию|не од\w+,? а |пачку|фотки|варианты|разны[ех]|столько же|оставши\w*|"
                    rf"доделай|{_NUM}(?= (?:вариант|штук)|(?: так(?:их|ие) же)?[.!…)]*$))\b")
_NEGATED = re.compile(r"\b(?:не|не надо|не нужно|не (?:делай|рисуй|создавай|собирай|используй)|а не|вместо|без) $")


_QUOTED = re.compile(r'«[^»]*»|“[^”]*”|"[^"]*"|`[^`]*`')
_DISTRIBUTE = re.compile(r"\b(?:по отдельности|отдельными (?:картинками|файлами|кадрами)|"
                         r"кажд\w* (?:на |в )?отдельн|по одн(?:ому|ой) [а-я]+ (?:для |на )?кажд\w*)")
_SUBJECTS = re.compile(r"\b(?:двое|трое|\d+|два|две|двух|три|трех|четыре|пять|несколько) " +
                       _ADJ + r"(?!" + _UNIT + r"\b)\w+ (?:в|с) разн\w* (?:поз\w*|образ\w*)\b")
_PREVIEW = re.compile(r"\b(?:(?:сначала|для начала|пока) (?:покажи |сделай )?(?:одну|один|одно|перв\w*)"
                      r"(?!.*\bпотом (?:еще|остальн|друг|втор))|посмотрю перв\w*|"
                      r"(?:остальны[ех]|дальше) (?:потом|если понравится|когда скажу))\b")
_REVIEW_EACH = re.compile(r"\b(?:кажд\w* .{0,50}(?:ответ|одобр|подтверж|разреш|соглас)|"
                          r"(?:ответ|одобр|подтверж|разреш|соглас)\w*.{0,35} кажд\w*)", re.I)


def review_each(text):
    return bool(_REVIEW_EACH.search(text))


def preview(text):
    return bool(_PREVIEW.search(normalize(text)))


def normalize(text):
    return " ".join(text.casefold().replace("ё", "е").split())


def acknowledgement(text):
    return bool(re.fullmatch(_COURTESY + r"[!.,… ]*", normalize(text)))


def follows(text):
    text = normalize(text)
    return bool(_EXTRA.search(text) or _MORE.search(text))


def topic(text):
    text = normalize(text)
    return bool(_DIFFERENT.search(text) or re.search(
        r"\b(?:фотк[иуа]|фоток|сним(?:ок|ки|ка|ков)|фотосесси[яю]|рисун(?:ок|к\w*)|"
        r"коллаж\w*|рендер\w*|ракурс\w*|селфи|фотосет\w*|арт(?:а|ов|ы)|стикер\w*)\b", text))


def _number(token):
    return _VALUE.get(token) or int(token)


def _size(match):
    low = _number(match["low"])
    high = _number(match["high"]) if match["high"] else low
    return Size(min(low, high), max(low, high), match["join"] == "или" and low != high)


def _positive(text, match):
    return not _NEGATED.search(text[:match.start()])


def _several(text):
    for m in _SERIES.finditer(text):
        if not _positive(text, m):
            continue
        if m[0] != "несколько":
            return True
        rest = text[m.end():].lstrip()
        if (not rest or rest[0] in ",.!…)(:" or re.match(
                _ADJ + rf"(?:{_UNIT}|{_VIEW}|штук[аи]?|таких|еще|сразу|разных|с|в|на)\b", rest)):
            return True
    for m in _PLURAL.finditer(text):
        before = text[:m.start()]
        if _positive(text, m) and not _REFERENCE.search(before) and not re.search(
                r"\b(?:из|по|с|для|этой|одной|моей|твоей|у) " + _ADJ + "$", before):
            return True
    if re.search(r"\b(?:много|побольше) " + _ADJ + _UNIT + r"\b", text):
        return True
    return any(_positive(text, m) for m in _DIFFERENT.finditer(text))


def _separate(text):
    if _DISTRIBUTE.search(text) or re.search(r"\bпо одн(?:ой|ому) \w+ для " + _AMOUNT, text):
        # Количество объектов становится количеством файлов только при явном разделении.
        if m := re.search(r"\b(?:кажд\w* из |для |нарисуй |изобрази |сделай )" + _AMOUNT + r" ", text):
            return _size(m)
        if re.search(r"\b\w+ и \w+\b", text):
            return Size(2, 2)
        return SERIES
    if re.search(r"\b(?:одну|одно|один) .{1,100}\b(?:и |а )?(?:другую|другое|другой|вторую|второе|второй)\b", text):
        return Size(2, 2)
    if re.search(r"\b(?:сначала )?(?:фото|кадр|картинк\w*) .{1,100}\bпотом (?:фото|кадр|картинк\w*|еще од\w*)\b", text):
        return Size(2, 2)


_SOURCE_BEFORE = re.compile(
    r"\b(?:из|с|на основе|по (?:образцу|примеру|мотивам)|использу(?:й|я)|возьми|для|у|вместо) "
    r"(?:(?:вот |всех |все )?(?:этих|эти|тех|те|моих|мои|приложенных|присланных|исходных) )?$")
_CAP = re.compile(r"\b(?:не (?:больше|более)|максимум|не свыше) " + _AMOUNT
                  + rf"(?: {_ADJ}(?:{_UNIT}|штук[иа]?|шт))?(?=$|[,.;!?…)]| (?:всего|в сумме|на всю серию)\b)")
CONFLICT = Size(0, 0)


def requested(text):
    """Верхний предел относится к выдаче целиком. «За вызов» и объекты сюжета не считаем."""
    text = normalize(_QUOTED.sub(" ", text))
    limit = _CAP.search(text)
    if not limit:
        return _requested(text)
    cap = _size(limit).maximum
    amount = _requested(text[:limit.start()] + " " + text[limit.end():])
    if amount is None or amount == SERIES:
        return ONE if cap == 1 else Size(1 if amount is None else 2, min(cap, BATCH))
    if amount.minimum > cap:
        return CONFLICT
    if amount.either and amount.maximum > cap:
        return Size(amount.minimum, amount.minimum)
    return amount if amount.maximum <= cap else Size(amount.minimum, cap)


def _requested(text):
    """None — нет нового указания количества. ONE — явно нужен один результат."""
    # После «на нём» описывается содержание готового листа.
    text = re.split(r"[,.:] (?:на (?:нем|ней)|внутри) ", text, maxsplit=1)[0]
    # Отделить входные файлы и отвергнутые варианты от результата до разбора
    # множественного числа. В «возьми две картинки» слово «картинки» тоже входное.
    outputs, views = [], []

    def classify(m):
        before, after = text[:m.start()], text[m.end():]
        series = re.search(r"\b(?:сери[яю]|подборк[ау]|пачк[ау]) (?:фото |картинок )?из $", before)
        source = (_SOURCE_BEFORE.search(before)
                  or re.match(r" (?:референс\w*|в качестве|как (?:образец|пример|референс\w*)|за (?:раз|вызов|ход))\b", after))
        if not _positive(text, m) or source and not series:
            return " "
        if re.search(r"\b(?:где|на (?:которой|котором)|с изображением) [^.,;!?]*$", before):
            return " "
        if before.endswith("по "):
            return " "
        (views if re.fullmatch(_VIEW, m["unit"]) else outputs).append(m)
        return m[0]

    remaining = _COUNT.sub(classify, text)
    def single_frame(m):
        if not _positive(text, m):
            return False
        # «На одном фото день, на другом ночь» распределяет сюжеты по файлам.
        paired = re.search(r"\b(?:на|в) (?:другом|другой|втором|второй)\b", text[m.end():])
        return not (paired and m[0].startswith(("на одном", "на одной", "в одном", "в одной")))

    if any(single_frame(m) for m in _FRAME.finditer(text)):
        # Панели внутри одного файла не считаются самостоятельными заказами.
        for m in outputs:
            if m["unit"].startswith(("коллаж", "сетк", "грид", "триптих", "диптих")):
                return _size(m)
        return ONE
    # Первый показ ограничивает текущий ход. Сохраняем полный размер для «продолжай».
    if preview(text) and (more := [m for m in outputs if _size(m).maximum > 1]):
        return _size(more[0])
    if _SINGLE.search(text) or not outputs and re.search(r"\b(?:вместе|в одной композиции)\b", text):
        return ONE
    if separate := _separate(text):
        return separate
    if tail := _TAIL.search(text):
        if _positive(text, tail):
            return _size(tail)
    if outputs:
        result = _size(outputs[-1])
        if each := re.match(r" (?:для )?кажд\w* из " + _AMOUNT + r"\b", text[outputs[-1].end():]):
            subjects = _size(each)
            if result.maximum * subjects.maximum <= 99:
                return Size(result.minimum * subjects.minimum, result.maximum * subjects.maximum,
                            result.either or subjects.either)
        return result
    if views:
        return _size(views[-1])
    if m := re.search(r"\b(?:несколько|сери[яю]|кадров|картинок|фото|штук|вариантов|снимков)"
                      r"(?: из)?[ (,:—-]+" + _AMOUNT + r"(?!\s*[:/хx×]\s*\d)", text):
        if _positive(text, m) and (m["high"] or re.match(r"(?:[\s).,!…]*$|[),.!…]| штук)", text[m.end():])):
            return _size(m)
    if m := re.fullmatch(_AMOUNT + r"(?: так(?:их|ие) же)?[.!)…]*", text):
        return _size(m)
    if _several(_SUBJECTS.sub(" ", remaining)):
        return SERIES
    return None


def resume(text):
    text = normalize(text)
    return bool(_MORE.search(text) and not _CHANGE.search(text) and not re.search(
        r"\b(?:раз|по одной|по одному|одну|один|одно|картинку|кадр|снимок|фотку|одну из)\b", text))


def continues_series(text, amount):
    """Глагол продолжения со словом «серия» не начинает новый заказ."""
    if not resume(text):
        return False
    return not amount or (amount == SERIES and bool(re.search(
        r"\b(?:продолж(?:ай|и|им)|доделай|дальше|оставши\w*|остальн\w*)\b", normalize(text))))


class Progress(NamedTuple):
    size: Size
    done: int = 0
    pending: bool = False

    def remaining(self):
        if not self.done or self.done >= self.size.maximum:
            return self.size
        if self.size.either and self.done >= self.size.minimum:
            return Size(self.size.maximum - self.done, self.size.maximum - self.done)
        return Size(max(1, self.size.minimum - self.done), self.size.maximum - self.done, self.size.either)


def previous_series(history):
    """Восстановить цикл серии по репликам и результатам только из разрешённой цепочки."""
    state = Progress(ONE)
    for step in history:
        text = step["text"]
        explicit = requested(text)
        if continues_series(text, explicit):
            # Новый цикл только после завершения предыдущего.
            if state.done >= state.size.maximum:
                state = Progress(state.size)
        else:
            state = Progress(ONE if explicit == CONFLICT else explicit or ONE)
        got = step.get("received", len(set(step.get("frames", ()))))
        chosen = step.get("requested", 0)
        size = state.size
        if not explicit and size == ONE and 1 < got <= BATCH:
            # Начало длинной серии могло выйти из окна диалога.
            size = Size(got, got)
        # Для свободного числа берём реальный размер заказа. Локальные отказы
        # и повторное получение статуса не должны увеличивать его.
        if size.minimum != size.maximum:
            total = max(chosen, got) + state.done
            if size.allows(total):
                size = Size(total, total)
        state = Progress(size, state.done + got, state.pending or step.get("pending", False))
    return state
