"""Разбор явных команд. Решение об изменении дела всегда зависит от состояния очереди."""
from dataclasses import dataclass
import re

from . import polish

# «Ну как там?» и короткие команды плееру не являются длительным поручением.
_QUEUE = re.compile(r"^(?:в очередь|добавь в очередь|следующее (?:дело|поручение)|"
                    r"новое поручение|поставь в очередь|поручение|сделай в фоне|займись в фоне)"
                    r"\s*[:,—-]?\s+(.+)", re.S | re.I)
_JOB = re.compile(r"^(?:(?:а ещё|а еще|ещ[её]|затем|после этого|потом|также|пожалуйста|заодно)[, ]+)*"
                  r"(?:исследуй|проверь|собери|сравни|подготовь|подбери|проанализируй|разберись|"
                  r"изучи|составь|рассчитай|доработай|исправь|найди|сделай отч[её]т|займись)\b", re.I)
_STATUS = re.compile(r"^(?:ну[ ,]+)?(?:как там|как дела|как успехи|как продвигается|что с (?:делом|заданием)|"
                     r"что делаешь|статус|чем занимаешься|покажи очередь|какие поручения)\b", re.I)
_AGAIN = re.compile(r"^(?:хорошо|спасибо|да|нет|ок|привет|продолжай|ладно|понятно|молодец|стоп|отмена)[.! ]*$", re.I)


# Проверяем вид просьбы раньше темы. Сравнение плееров и команда плееру — разные действия.
_REVISION = re.compile(
    r"^(?:поправка|уточнение|уточняю|к текущему (?:делу|заданию|поручению)|"
    r"измени (?:цель|задание)|учти|добавь к (?:заданию|поиску)|исключи|ограничь|"
    r"сделай по-другому|без расходов|бюджет (?:до|не более|\d))\b", re.I)
_QUICK = re.compile(
    r"^(?:(?:лучше|только|пожалуйста|а ещё|а еще)[, ]+)*"
    r"(?:(?:включи|выключи|переключи|останови|пропусти|перемотай|поставь|убавь|прибавь|напомни)\b|"
    r"(?:проверь|найди|подбери)\s+(?:мне\s+)?(?:песн\w*|трек\w*|музыку|плейлист\w*|таймер\w*|радио)\b)",
    re.I)
_TALK = re.compile(
    r"^(?:только что|только (?:я|ты|мы|сейчас|не говори)|лучше (?:бы|уж|стало|всего)|"
    r"(?:(?:лучше|только|а|ну)[, ]+)*(?:расскажи|скажи|объясни|поговорим|давай поговорим|"
    r"подожди|погоди|постой|пауза|как (?:ты|дела)))\b", re.I)
_UNCLEAR = re.compile(
    r"^(?:лучше|только|вместо|а может|давай лучше|поменяй|замени|добавь|убери|давай вместо)\b\s*[^.?!…\s]", re.I)


_BACKGROUND = re.compile(
    r"^(?:(?:можешь|сможешь)(?:\s+ты)?\s+)?(?:в фоне|в фоновом режиме)\s+"
    r"((?:сравни(?:ть)?|исследуй|исследовать|провер(?:ить|ь)|най(?:ди|ти)|"
    r"подготов(?:ить|ь)|соб(?:ери|рать)|под(?:бери|обрать)|изуч(?:и|ить)|проанализир(?:уй|овать))\s+.+)", re.I | re.S)
_NO_QUEUE = re.compile(
    r"\b(?:(?:ничего|никуда|пока|это|больше)\s+)*не\s+(?:надо|нужно|стоит|добавляй|добавлять|"
    r"ставь|ставить|клади|отправляй|записывай|запускай|создавай|помещай|трогай|меняй)\b", re.I)
_NO_ACTION = re.compile(
    r"\b(?:ничего (?:пока )?не (?:делай|запускай|предпринимай|меняй|надо делать|нужно делать)|"
    r"не (?:делай|запускай|меняй) (?:пока )?ничего|я не прошу (?:тебя )?(?:включать|ставить|делать|запускать)|"
    r"(?:я )?(?:только|просто) (?:спрашиваю|спросил[аи]?|рассуждаю|интересуюсь|обсуждаю|прикидываю)|"
    r"без (?:запуска|выполнения|каких-либо действий)|только (?:объясни|расскажи))\b", re.I)
_EXPLAIN = re.compile(
    r"^(?:(?:а|ну|просто|только|пожалуйста|слушай|скажи)[, ]+)*"
    r"(?:хочу (?:лишь )?(?:понять|узнать)|мне (?:интересно|любопытно)|"
    r"(?:объясни|расскажи|подскажи|поясни|напомни)[ ,]+(?:как|почему|зачем|что|можно ли|знаешь ли)|"
    r"что (?:значит|означает|будет|произойд[её]т)|(?:когда|если) (?:бы )?я (?:скажу|попрошу|напишу)|"
    r"(?:зачем|почему) (?:ты|вы|нужно|надо)|(?:покажи[, ]+)?как (?:мне |вообще |можно |у тебя )?"
    r"(?:поставить|настроить|выключить|включить|создать|запустить|остановить|изменить|удалить|"
    r"нарисовать|сгенерировать|добавить|отправить|отменить|работа\w*|устроен\w*|пользоваться))\b", re.I)
# Вторая просьба может быть настоящим действием после вопроса. Цитаты вычищены заранее.
_NEXT = re.compile(
    r"(?:[,;.!?]|\b(?:и|а|потом|теперь|затем|заодно))\s*(?:а |и )?(?:теперь |потом )?(?:пожалуйста,? )?"
    r"(?:поставь|добавь|включи|запусти|напомни|пришли|отправь|нарисуй|сгенерируй|сделай|"
    r"исследуй|установи|измени|перерисуй|отмени|создай|выключи|открой|проверь|сравни|найди)\b", re.I)
_ARCHIVE = re.compile(
    r"\b(?:в (?:нашей |прошлой )?(?:истории|переписке|памяти|беседе|архиве)|"
    r"так(?:ой|ое|ую) же (?:изображение|фото|рисунок|кадр)|"
    r"из (?:нашей |прошлой )?(?:истории|переписки|памяти|беседы|архива)|"
    r"(?:ты|мы) (?:уже |раньше |вчера )?(?:отправляла|присылала|обсуждали|выбирали|решили|рисовала))\b", re.I)
_STATE = re.compile(
    r"\b(?:сколько (?:времени )?осталось|готов[оыа]? ли|(?:текущий )?статус|состояние|"
    r"что с|осталось ли|очередь|на каком этапе)\b", re.I)
_OBJECT = re.compile(
    r"\b(?:таймер\w*|песн\w*|плейлист\w*|трек\w*|радио|картинк\w*|фото\w*|фотк\w*|"
    r"изображени\w*|кадр\w*|рисун\w*|напоминани\w*|поручени\w*|генераци\w*|задани\w*)\b", re.I)
_MEDIA = re.compile(r"\b(?:фото|фотк\w*|картинк\w*|кадр\w*|изображени\w*|рисунок|снимок|селфи)\b", re.I)
_SHORT_EDIT = re.compile(r"^(?:добавь|убери|замени|поменяй|исправь|доработай|измени)\b", re.I)
_PROMPT = re.compile(r"\b(?:промп?т\w*|описани\w* для (?:генерации|картинки))\b", re.I)
_HINTS = {
    "explain": "Обсуждение или вопрос о способе действия. Ответь без выполнения обсуждаемой команды.",
    "status": "Проверь состояние уже запрошенного действия. Не повторяй запуск.",
    "history": "Нужен прежний результат. Сверь переписку. Не выдавай новую работу за найденную.",
    "queue": "Заказ на очередь не подтверждён. Не добавляй дело. При необходимости уточни задачу.",
    "unclear": "Если непонятно, что именно изменить, сначала уточни это в ответе.",
}


@dataclass(frozen=True)
class Interpretation:
    route: str = "chat"
    mode: str = ""
    goal: str = ""

    @property
    def hint(self):
        return _HINTS.get(self.mode, "")

    @property
    def readonly(self):
        return self.mode in {"explain", "status", "queue"}


def aside(text: str) -> bool:
    text = text.strip()
    return bool(not text or _STATUS.match(text) or _AGAIN.match(text) or _QUICK.match(text)
                or _TALK.match(text))


def interpret(text: str) -> Interpretation:
    """Отдельно определяем маршрут и ограничения. Вопросительный знак не отменяет просьбу."""
    raw = text.strip()
    clean = " ".join(polish._LITERALS.sub(" ", raw[:6000]).split())
    if not clean:
        return Interpretation(mode="explain" if raw.startswith(("«", '"', "“", "`", ">")) else "")
    mixed = _NEXT.search(clean)
    if not mixed and (_NO_ACTION.search(clean) or _EXPLAIN.match(clean)):
        return Interpretation(mode="explain")
    command = _QUEUE.match(raw) or _BACKGROUND.match(raw)
    if re.search(r"\bв очередь\b", clean, re.I):
        # Отрицание может стоять после предмета или после основного поручения.
        clause = next((part for part in re.split(r"[;.!?]", clean) if re.search(r"\bв очередь\b", part, re.I)), "")
        if _NO_QUEUE.search(clause) and (not command or not _JOB.match(command[1])):
            return Interpretation(mode="queue" if command else "")
    if not mixed and (
            _STATE.match(clean) and _OBJECT.search(clean)
            or re.match(r"^(?:что с |как там |где )?(?:поручение|дело|задание|картинка|таймер|генерация)"
                        r"\s+(?:№|#|на паузе|отменено|готов\w*|уже|сейчас|запущен\w*|выполнен\w*|в очереди)", clean, re.I)
            or re.match(r"^в очередь (?:ты |уже )?(?:что|сколько|добавила|поставила|попало)\b", clean, re.I)):
        return Interpretation(mode="status")
    if command:
        goal = command[1].strip()
        body = polish._LITERALS.sub(" ", goal[:6000]).strip(" :,—-?.!")
        if (not re.search(r"\w", body) or _NO_QUEUE.match(body) or _EXPLAIN.match(body) or
                re.fullmatch(r"(?:что|что-то|ничего|пока|пожалуйста|отменяется|готово|ещ[её])", body, re.I)):
            return Interpretation(mode="queue")
        return Interpretation("queue", goal=goal)
    if re.fullmatch(r"(?:(?:добавь|поставь|запиши) )?в очередь[?.!… ]*", clean, re.I):
        return Interpretation(mode="queue")
    if _REVISION.match(clean):
        if re.fullmatch(r"(?:учти|исключи|ограничь|измени цель|добавь к (?:заданию|поиску))[, .?!…]*", clean, re.I):
            return Interpretation(mode="unclear")
        if re.match(r"^учти[ ,]+(?:что )?(?:мне (?:не )?нрав\w+|я (?:не )?(?:люблю|предпочитаю))\b", clean, re.I):
            return Interpretation()
        if _CORRECTION.match(clean) and paused_revision(raw) is None:
            return Interpretation()
        return Interpretation("revise")
    if _SHORT_EDIT.match(clean) and (_MEDIA.search(clean) or _OBJECT.search(clean)) and not re.search(
            r"\b(?:к заданию|к поручению|к поиску|к текущему)\b", clean, re.I):
        return Interpretation()
    job = _JOB.match(clean)
    if job:
        verb, subject = job[0].lower().split()[-1], clean[job.end():].strip(" ,.?!…")
        if verb in {"проверь", "найди", "подбери"}:
            if _ARCHIVE.search(subject):
                return Interpretation(mode="" if mixed else "history")
            if _STATE.search(subject) and _OBJECT.search(subject):
                return Interpretation(mode="" if mixed else "status")
            if verb == "проверь" and re.match(r"^(?:мой |мои |этот |мне )?(?:таймер\w*|напоминани\w*)\b", subject, re.I):
                return Interpretation(mode="" if mixed else "status")
        if verb in {"составь", "подготовь", "исправь"} and _PROMPT.search(subject):
            return Interpretation()
        if not subject and not verb.startswith("отч"):
            return Interpretation(mode="unclear")
    if aside(clean):
        return Interpretation()
    if job:
        return Interpretation("job")
    if _UNCLEAR.match(clean):
        return Interpretation("clarify", "unclear")
    return Interpretation()


def classify(text: str) -> str:
    return interpret(text).route


def goal_text(text: str) -> str:
    return interpret(text).goal or text.strip()


def continues_study(text: str, state: dict) -> bool:
    """Предмет текущего вопроса важен. Явное «В очередь» всегда создаёт отдельное дело."""
    if re.match(r"^(?:а ещ[её]|ещ[её]|затем|потом|заодно|после этого|также)\b", text, re.I):
        return False
    topic = str(state.get("direction") or "") + " " + str((state.get("pending") or {}).get("question", ""))
    command = _JOB.sub("", text, count=1)
    def terms(line):
        return {word[:6] for word in re.findall(r"[а-яa-z0-9]{5,}", line.lower().replace("ё", "е"))
                if word not in {"сравнить", "нужно", "именно", "какие", "выбрать", "другие", "лучше", "проверить"}}
    return bool(terms(topic) & terms(command))


_CORRECTION = re.compile(r"^(?:уточнение|уточняю|поправка)\b"
                         r"(?:\s+к\s+(?:приостановленному\s+)?(?:делу|поручению|заданию)\b)?", re.I)


def paused_revision(text):
    """Явная непустая поправка. Ноль означает отсутствие номера, None — не применять."""
    text = text.strip()
    header = _CORRECTION.match(text)
    if not header:
        return None
    rest = text[header.end():].lstrip()
    number = 0
    if rest.startswith(("№", "#")):
        target = re.match(r"[№#]\s*([1-9][0-9]{0,17})(?=$|[\s:,—-])", rest)
        if not target:
            return None
        number = int(target[1])
        rest = rest[target.end():]
    return number if re.search(r"\w", rest) else None


def choice(text: str) -> str:
    reply = text.casefold().strip(" .!…")
    if reply in {"к текущему", "к текущему делу", "это уточнение", "уточнение", "да, к текущему", "к этому же", "к этому делу"}:
        return "revise"
    if reply in {"в очередь", "новое дело", "новое поручение", "отдельно", "это отдельно", "отдельным делом"}:
        return "queue"
    if reply in {"не меняй", "ничего не меняй", "просто разговор", "оставь как есть"}:
        return "keep"
    return ""
