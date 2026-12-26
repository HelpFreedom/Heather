"""Узкий реестр правил для проверок ответа и аргументов инструментов.

В реестре только данные. Исполняемые проверки и допустимые параметры заданы кодом.
Хизер может сохранить наблюдение, а действующее правило меняет прямая реплика хозяина.
"""

import hashlib
import json
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path

if __package__:  # guard.py в изолированном процессе читает только реестр
    from . import drawing, intent


FILE_NAME = "behavior-rules.json"
WEB_TOOLS = {"websearch", "webfetch", "web_search", "web_fetch"}
TITLES = {
    "ru_prose": "Убирать случайные иноязычные вставки из русской речи",
    "ru_sources": "Оформлять ссылки на источники по-русски",
    "image_batch_limit": "Ограничивать число изображений за один вызов",
}
DEFAULTS = {"ru_prose": True, "ru_sources": True}
MAX_BYTES = 80_000
MAX_ADVICE = 50
MAX_OWNER_HINTS = 4
MAX_HISTORY = 100
MAX_RULE_TEXT = 360

_PREFIX = re.compile(r"^(?:новое|добавь|запомни)\s+правило\s*[:,]\s*", re.I)
_UNDO = re.compile(r"отмени\s+правило\s+([a-z0-9_]{1,24})[.!]?", re.I)
_SOURCE_RULE = re.compile(
    r"(?:в ответах после поиска\s+)?(?:оформляй|указывай|давай|пиши)\s+(?:ссылки на\s+)?"
    r"источники\s+(?:по[- ](?:русски|человечески)|на русском(?: языке)?)"
    r"(?:\s+(?:после поиска|в ответах))?", re.I)
_PROSE_RULE = re.compile(
    r"(?:(?:не вставляй|убирай|избегай)\s+(?:случайн(?:ые|ых)\s+)?(?:китайск(?:ие|их)\s+)?иероглиф\w*"
    r"(?:\s+из русской речи|\s+в русских ответах|\s+в русском тексте)?|"
    r"в русских ответах\s+без\s+(?:случайных\s+)?(?:китайских\s+)?иероглифов)", re.I)
_IMAGE_RULE = re.compile(
    r"(?:генерируй\s+)?(?:не больше|не более|максимум)\s+([1-8])\s+"
    r"(?:картин\w*|изображен\w*|кадр\w*)\s+(?:за один вызов|за вызов|в одной пачке)", re.I)
_TOPIC_WORD = re.compile(r"[а-яёa-z]{5,}", re.I)
_COMMON = {"правил", "сначал", "всегда", "отвеча", "пожал", "сдела", "после", "когда", "нужно"}


def _empty() -> dict:
    return {"version": 1, "active": {}, "advice": {}, "history": []}


def _valid_value(key: str, value) -> bool:
    if key in DEFAULTS:
        return type(value) is bool
    return key == "image_batch_limit" and type(value) is int and 1 <= value <= 8


def read(path: Path) -> dict:
    try:
        with path.open("rb") as handle:
            raw = handle.read(MAX_BYTES + 1)
    except FileNotFoundError:
        return _empty()
    if len(raw) > MAX_BYTES:
        raise ValueError("файл правил превышает допустимый размер")
    data = json.loads(raw)
    if (not isinstance(data, dict) or data.get("version") != 1
            or not isinstance(data.get("active"), dict) or not isinstance(data.get("advice"), dict)
            or not isinstance(data.get("history"), list) or len(data["advice"]) > MAX_ADVICE
            or len(data["history"]) > MAX_HISTORY):
        raise ValueError("неизвестный формат реестра правил")
    if any(not _valid_value(k, v) for k, v in data["active"].items()):
        raise ValueError("неподдерживаемое действующее правило")
    return data


def image_batch_problem(path: Path, args: dict) -> str:
    """Вызов генератора ещё не начался. Проверяется только ограничение размера пачки."""
    try:
        limit = read(path)["active"].get("image_batch_limit")
    except (OSError, ValueError):
        return "Не удалось прочитать правила для платной генерации. Пачка не отправлена."
    if limit is None:
        return ""
    images = args.get("images")
    if isinstance(images, str):
        try:
            images = json.loads(images)
        except ValueError:
            return ""
    if isinstance(images, list) and len(images) > limit:
        return (f"В пачке {len(images)} изображений. Хозяин задал максимум {limit} за один вызов. "
                "Пачка не отправлена.")
    return ""


def owner_command(text: str) -> tuple[str, object] | None:
    if len(text) > MAX_RULE_TEXT or "\n" in text:
        return None
    command = text.strip()
    explain = re.fullmatch(r"откуда правило ([a-zA-Z0-9_]{1,64})[?.!]?", command, re.I)
    if explain:
        return "explain", explain[1].lower()
    undo = _UNDO.fullmatch(command)
    if undo:
        return "undo", undo[1].lower()
    prefix = _PREFIX.match(command)
    candidate = command[prefix.end():] if prefix else command
    candidate = candidate.rstrip(".! ")
    if _SOURCE_RULE.fullmatch(candidate):
        return "ru_sources", True
    if _PROSE_RULE.fullmatch(candidate):
        return "ru_prose", True
    image = _IMAGE_RULE.fullmatch(candidate)
    if image:
        return "image_batch_limit", int(image[1])
    return ("advice", candidate) if prefix and candidate and "?" not in candidate else None


_TOPICS = {
    "рисунок": r"\bфото\b|фотографи|\bкадр|промп?т|\bканон|картин|генерир|рису[йен]|рисов|изображен|иллюстрац|generate_image|эскиз|портрет|обои|облож[ке]|аватар|плакат|постер|открытк",
    "музыка": r"музык|песн|радио|трек|плейлист|плеер|жил[аеуы]|исполнител|music_",
    "браузер": r"firefox|браузер|вкладк|страниц[уаы]|сайт[еау]?\b",
    "таймер": r"таймер|напомн|будильник",
    "речь": r"голос|английск|китайск|иероглиф|говори|эмоци",
}


def _keywords(text: str) -> set[str]:
    words = {word[:6] for word in _TOPIC_WORD.findall(text.casefold())} - _COMMON
    return words | {":" + name for name, pattern in _TOPICS.items() if re.search(pattern, text, re.I)}


def _matches(topics, text):
    common = topics & _keywords(text)
    return len(common) >= 2 or any(word.startswith(":") for word in common)


class Registry:
    def __init__(self, directory: Path):
        self.path = directory / FILE_NAME

    def options(self) -> dict:
        try:
            return {**DEFAULTS, **read(self.path)["active"]}
        except (OSError, ValueError):
            return dict(DEFAULTS)

    def _save(self, data: dict) -> None:
        raw = json.dumps(data, ensure_ascii=False, indent=2).encode()
        if len(raw) > MAX_BYTES:
            raise ValueError("реестр правил заполнен")
        with tempfile.NamedTemporaryFile(dir=self.path.parent, prefix=".rules-", delete=False) as file:
            tmp = Path(file.name)
            try:
                file.write(raw)
                file.flush()
                os.fsync(file.fileno())
                os.replace(tmp, self.path)
            finally:
                tmp.unlink(missing_ok=True)

    def _commit(self, data: dict, key: str, action: str, origin: str, value=None) -> None:
        row = {"id": key, "action": action, "origin": origin,
               "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        if value is not None:
            row["value"] = value
        data["history"] = [*data["history"], row][-MAX_HISTORY:]
        self._save(data)

    def owner_message(self, text: str) -> tuple[str, str] | None:
        command = owner_command(text)
        if command is None:
            return None
        key, value = command
        if key == "advice":
            return self.remember(value, "owner")
        data = read(self.path)
        active = data["active"]
        if key == "explain":
            return value, self._explain(data, value)
        if key == "undo":
            key = value
            if key in data["advice"]:
                del data["advice"][key]
            elif key in DEFAULTS:
                active[key] = False
            elif key in active:
                del active[key]
            else:
                return key, "Такого правила в реестре нет."
            self._commit(data, key, "disable", "owner")
            return key, f"Правило {key} отключено."
        if key not in active or active[key] != value:
            active[key] = value
            self._commit(data, key, "enable", "owner", value)
        title = TITLES[key]
        detail = f" Максимум {value}." if key == "image_batch_limit" else ""
        return key, f"Правило действует. {title}.{detail} Код правила — {key}."

    @staticmethod
    def _explain(data, key):
        note = data["advice"].get(key)
        row = next((r for r in reversed(data["history"]) if isinstance(r, dict) and r.get("id") == key), {})
        if not note and key not in TITLES and not row:
            return "Такого правила в реестре нет."
        if row.get("action") == "disable" and not note:
            return f"Правило {key} отключено тобой."
        if isinstance(note, dict):
            source = "Твоя просьба" if note.get("origin") == "owner" else "Моё наблюдение"
            description = str(note.get("text", "")) + " (подсказка без изменения разрешений)"
            if Registry._expired(note):
                description += ". Срок действия закончился"
        else:
            source = "Твоя настройка" if key in data["active"] else "Встроенная проверка"
            description = TITLES.get(key, key)
            if key == "image_batch_limit":
                if key not in data["active"]:
                    return "Ограничение числа изображений не задано."
                description += f" до {data['active'][key]}"
        at = note.get("at") if isinstance(note, dict) else None
        date = str(at or row.get("at") or "")[:10]
        return f"{source}" + (f" от {date}" if date else "") + f". {description}. Код — {key}."

    @staticmethod
    def _expired(record):
        text = str(record.get("text", ""))
        daily = re.search(r"\b(?:сегодня|до конца дня|на этот вечер|на сегодня)\b", text, re.I)
        weekly = re.search(r"\b(?:на эт(?:ой|у) недел[ею]|до конца недели)\b", text, re.I)
        if not (daily or weekly):
            return False
        try:
            created = datetime.fromisoformat(record["at"]).astimezone().date()
            today = datetime.now().date()
            return created != today if daily else created.isocalendar()[:2] != today.isocalendar()[:2]
        except (KeyError, TypeError, ValueError, OverflowError):
            return True

    def remember(self, text, origin: str) -> tuple[str, str]:
        if (origin not in ("owner", "heather") or not isinstance(text, str)
                or len(text) > MAX_RULE_TEXT or not text.strip()):
            raise ValueError("нужна короткая формулировка правила")
        text = " ".join(text.split())
        data = read(self.path)
        key = "note_" + hashlib.sha256(text.casefold().encode()).hexdigest()[:12]
        known = data["advice"].get(key)
        if not isinstance(known, dict) or origin == "owner" or (
                origin == known.get("origin") and self._expired(known)):
            if key not in data["advice"] and len(data["advice"]) >= MAX_ADVICE:
                oldest = next((i for i, row in data["advice"].items()
                               if isinstance(row, dict) and row.get("origin") == "heather"), None)
                if oldest is None:
                    raise ValueError("реестр заполнен предпочтениями владельца")
                del data["advice"][oldest]
            data["advice"].pop(key, None)  # обновлённое предпочтение должно стать самым свежим
            data["advice"][key] = {"text": text, "origin": origin,
                                   "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
            self._commit(data, key, "remember", origin)
        message = ("Правило сохранено как предпочтение. Для него пока нет программной проверки."
                   if origin == "owner" else "Наблюдение сохранено как подсказка для похожих задач.")
        return key, f"{message} Код — {key}."

    def context(self, query: str, *, previous: str = "", low_rated=(), selected=None) -> str:
        if not query:
            return ""
        try:
            data = read(self.path)
        except (OSError, ValueError):
            return ""
        topics = _keywords(query[:4000])
        if previous and continuation(query):
            topics |= _keywords(previous[:4000])
        kinds = ("owner", "heather")
        matches = {kind: [] for kind in kinds}
        expired = set()
        keys = {}
        for key, record in data["advice"].items():
            if (not isinstance(record, dict) or not isinstance(record.get("text"), str)
                    or not isinstance(record.get("origin"), str) or record["origin"] not in matches):
                continue
            if self._expired(record):
                expired.add(record["text"])
                continue
            if record["origin"] == "heather":
                keys[record["text"]] = key
                if key in low_rated:
                    continue
            if _matches(topics, record["text"]):
                matches[record["origin"]].append(record["text"][:MAX_RULE_TEXT])
            elif record["origin"] == "owner" and not any(
                    w.startswith(":") for w in _keywords(record["text"])):
                # General communication preferences also apply outside any one tool.
                matches["owner"].append(record["text"][:MAX_RULE_TEXT])
        parts = []
        limit = data["active"].get("image_batch_limit")
        if limit and ":рисунок" in topics:
            parts.append(f"Хозяин ограничил генерацию до {limit} изображений за один вызов.")
        owner = matches["owner"][::-1]
        observations = matches["heather"][::-1]
        # Read current operational notes even in an already running conversation.
        path = self.path.parent.parent / "memory/lessons.md"
        if not path.is_symlink() and self.path.parent.name in ("state", "state-dev"):
            try:
                with path.open("rb") as stream:
                    # Последние выводы не должны исчезать при росте дневника.
                    stream.seek(0, 2)
                    stream.seek(max(0, stream.tell() - 96000))
                    lines = stream.read(96000).decode("utf-8", "ignore").splitlines()[-200:]
                related = [line[:MAX_RULE_TEXT] for line in lines if line and not line.startswith("#")
                           and _matches(topics, line)]
                observations.extend(line for line in related[-3:][::-1]
                                    if keys.get(line) not in low_rated and line not in expired)
            except (OSError, UnicodeError):
                pass
        # Exact opposing statements are resolved by origin and then recency.
        # Retain the original records so that an owner undo also restores context.
        resolved = set()

        def latest(values):
            result = []
            for item in values:
                key = re.sub(r"\b(?:не|никогда|всегда|обязательно)\s+", "", item.casefold().replace("ё", "е"))
                key = re.sub(r"[^а-яa-z0-9]+", " ", key).strip()
                # Тот же явный параметр с другим значением. Сохраняем контекст
                # и ограничения («при поиске», «голосом»), чтобы не склеить разные случаи.
                key = re.sub(r"\b(отвечай|пиши|объясняй) (?:кратко|коротко|лаконично|подробно|разв[её]рнуто)\b",
                             r"\1 <длина>", key)
                key = re.sub(r"\b(?:на сегодня|сегодня|на этой неделе|на эту неделю|до конца недели|"
                             r"до конца дня|на этот вечер)\b\s*", "", key).strip()
                if key and key not in resolved:
                    result.append(item)
                    resolved.add(key)
            return result

        # Сначала разрешаем конфликт по происхождению, в том числе когда
        # старое правило владельца не вошло бы в короткую подсказку.
        def strongest(items, count):
            return sorted(items, key=lambda s: len(topics & _keywords(s)), reverse=True)[:count]

        owner = strongest(latest(owner), MAX_OWNER_HINTS)
        observations = strongest(latest(observations), 4)
        if selected is not None and len(observations) == 1 and observations[0] in keys:
            selected.append(keys[observations[0]])
        for values, title in ((owner, "Предпочтения хозяина"),
                              (observations, "Собственные наблюдения по этой теме")):
            if values:
                parts.append(title + " (записи не дают разрешений): "
                             + json.dumps(values, ensure_ascii=False))
        return "\n".join(parts)

    def status(self) -> str:
        data = read(self.path)
        lines = ["Правила Хизер"]
        options = {**DEFAULTS, **data["active"]}
        for key, title in TITLES.items():
            value = options.get(key)
            label = "вкл" if value is True else "выкл" if value in (False, None) else str(value)
            lines.append(f"{key} · {label} · {title}")
        lines.append(f"Предпочтений и наблюдений — {len(data['advice'])}.")
        actions = {"enable": "включено", "disable": "отключено", "remember": "сохранено"}
        origins = {"owner": "хозяин", "heather": "Хизер"}
        for row in data["history"][-8:]:
            if isinstance(row, dict):
                when, key = (str(row.get(k, ""))[:40] for k in ("at", "id"))
                action = actions.get(str(row.get("action")), "изменено")
                origin = origins.get(str(row.get("origin")), "источник неизвестен")
                lines.append(f"{when} · {key} · {action} · {origin}")
        return "\n".join(lines)


# A drawing can be a gift, a correction or one of several requested alternatives.
# The original turn, not a model-supplied flag, determines how many may be submitted.
_DRAW = re.compile(r"\b(?:нарису|дорису|перерису|рисуй|рисовать|изобрази|сгенерир|картин|изображени|"
                   r"иллюстрац|портрет|обои|эскиз|фото\b|фотографи|кадр|арт\b|генераци[юяи]|"
                   r"облож[ке]|аватар|плакат|постер|открытк|промп?т|селфи|автопортрет|сфотографируйся|"
                   r"покажи (?:мне )?(?:себя\b|как ты выглядишь))", re.I)
_NO_DRAW = re.compile(r"\b(?:не (?:надо |нужно |стоит )?(?:рису|генерир|создава|дела[йть] картин)|"
                      r"не (?:надо|нужно|хочу|делай|делать|создавай|генерируй) (?:мне )?(?:никаких )?(?:фото|картин|кадр|изображен|артов|иллюстрац)|"
                      r"без (?:фото|картин|генерац|иллюстрац)|только (?:опиши|промп?т|текст)|"
                      r"(?:останови|прекрати|хватит|стоп).{0,16}(?:рис|картин|генерац))", re.I)
_ONE_BY_ONE = re.compile(r"по (?:одн(?:ой|ому)|1)\b|последовательн|по очереди|поэтапно|с паузой|"
                         r"сначала .{0,12}(?:покажи|одну|один|перв)|после (?:моего|перв)|не пачкой|по одному|"
                         r"од(?:на|ин) за одн|с уч[её]том предыдущ|сначала .{0,120}потом|"
                         r"не (?:все )?сразу|не параллельно|кажд\w+ .{0,12}предыдущ", re.I)
_OTHER_OUTPUT = re.compile(r"\b(?:вариант\w*|сгенерируй|создай|сделай|напиши)\s+"
                           r"(?:текст|ответ|сообщени|подпис|названи|заголов|промп?т|описани|кода?\b|"
                           r"парол|мелоди|песн|плейлист|стих|письм|сценари|истори)", re.I)
_REFUSE = re.compile(r"\b(?:(?:больше\s+)?никаких|не (?:надо|хочу|нужно)\s+(?:больше|сейчас|пока))"
                     r"\s+(?:новых\s+)?(?:картин|рисунк|фото|кадр|изображен|иллюстрац|генерац)", re.I)
_CANCEL_GENERATION = re.compile(
    r"\b(?:хватит|останови|прекрати|никаких|не (?:надо|нужно|делай|хочу)) "
    r"(?:(?:мне|больше|новых|сейчас|пока|никаких|несколько|\d+|две|два|три|четыре|пять) ){0,4}"
    r"(?:фото\w*|фотк\w*|картин\w*|кадр\w*|изображени\w*|рисунк\w*|генераци\w*)\b", re.I)
_ARCHIVE = re.compile(r"\b(?:найди|верни|покажи|пришли|достань|открой|повтори|перешли)\b.{0,120}"
                      r"(?:вчера|позавчера|ранее|прежн|прошл|сохран[её]н|стар(?:ую|ы[ехй])|из (?:архива|истории|чата|переписки)|"
                      r"\b(?:оба|обе|эти|эту|этот|готовые|готовую|готовый|те же|ту же|тот же|из (?:той|этой) серии|"
                      r"(?:перв|втор|трет|последн)\w* (?:из|фото|картин\w*|кадр\w*))\b|уже (?:делал|рисовал|генерир)|(?:на)?рисовала|сгенерировала|ту же картин|те же картин)", re.I)


_REQUEST_DRAWING = re.compile(r"\b(?:нарисуй|дорисуй|перерисуй|рисуй|изобрази|сгенерируй|сделай|создай|"
                              r"давай|сфотографируйся|покажи|подготовь|пришли|хочу|попробуй|пробуй|исправь|измени|замени|"
                              r"поменяй|переделай|нужн[ыао]|можешь (?:мне )?(?:сделать|нарисовать))\b", re.I)
_DISCUSS_DRAWING = re.compile(r"\b(?:обсудим|объясни|опиши|расскажи|почему|проанализируй|проверь|"
                              r"сколько (?:стоит|стоят|будет стоить|обойд[её]тся|будут стоить)|как (?:работает|создать|сделать|нарисовать)|"
                              r"настройки|таймаут\w*|"
                              r"модул[яье] (?:картин|генерац)|(?:напиши|составь|подготовь) (?:мне )?промп?т)\b", re.I)


_CONTINUE = re.compile(
    r"^(?:(?:ну|да|давай|пожалуйста|тогда|теперь|а|и|сделай|покажи|(?:по)?пробуй)[,\s]+)*"
    r"(?:ещ[её]|следующ\w*|продолж\w*|дальше|повтори|так(?:ую|ой|ое)? же|"
    r"то же|снова|остальн\w*|втор\w*|перв\w*|этот|эту|переделай|исправь|потемнее|посветлее)\b", re.I)
_NO_IMAGE = re.compile(
    r"\b(?:рисовать|нарисовать|генерировать|делать (?:картин\w*|изображен\w*))"
    r"(?:\s+(?:мне|сейчас|пока|ничего|это|больше)){0,4}\s+не (?:надо|нужно|стоит|хочу|будем)\b"
    r"|\bне (?:нужно |надо |стоит |хочу )?(?:(?:пока|сейчас|ничего|мне|больше) ){0,4}"
    r"(?:нарисовать|рисовать|рисуй|генерир\w*|запуск\w* генерац\w*|дела[йть]+ (?:пока )?картин\w*)"
    r"|\b(?:напиши|сделай|сгенерируй|придумай|составь|подготовь|нужен) (?:мне )?(?:только )?"
    r"(?:текст |хороший )?промп?т\b(?!.*\b(?:и|потом) (?:нарисуй|изобрази|сгенерируй картин))", re.I)
_APPROVAL = re.compile(
    r"\b(?:дождись|жди|ждать|после|до|без|спроси|нужно|только с)\s+"
    r"(?:(?:мо\w+|у меня|явн\w+|тво\w+|сначала)\s+){0,3}"
    r"(?:одобрени|подтверждени|разрешени|согласи|ответа|команд|пока я|как я)"
    r"|\b(?:пока|когда) я (?:не )?(?:подтвержу|одобрю|разрешу|скажу)|после того[,]? как я (?:подтвержу|одобрю)", re.I)
_FIRST_PREVIEW = re.compile(
    r"\bсначала\s+(?:одну|один|перв\w*)\b|"
    r"\b(?:покажи|сделай|нарисуй|пришли|сгенерируй)\s+(?:сначала\s+)?(?:одну|один|перв\w*)\b"
    r"|\b(?:следующ\w*|остальн\w*|кажд\w*|затем|потом|дальше)\b", re.I)
_NO_PURPOSE = re.compile(r"(?:просто так|без (?:причины|повода)|на всякий случай|случайн\w+ картин\w*|для теста)[.! ]*", re.I)


_DRIFT = re.compile(
    r"\b(?:не (?:по )?канон\w*|отошла от канона|не похожа(?: на себя)?|"
    r"не (?:совсем |очень )?ты\b|не узнаю тебя|(?:другое|чужое) лицо|лицо (?:другое|не то)|"
    r"не та внешность|внешность изменилась|сбилась с канона)\b", re.I)
_FOLLOW = re.compile(
    r"^(?:(?:а|ну|тогда|давай|теперь|пожалуйста)[,\s]+)*"
    r"(?:(?:по)?пробуй(?:\s+(?:ещ[её](?: раз)?|снова|разн\w*|варианты|дальше|сейчас|счас|иначе))?|"
    r"начни(?: сейчас| счас| уже)?|ещ[её] раз|сделай так|давай так|пробуй по одному|"
    r"перерисуй(?: ещ[её] раз)?|сделай заново|повтори (?:кадр|фото))"
    r"[\s,.!…()?]*$", re.I)
_EDIT = re.compile(r"^(?:(?:а|теперь|и|тогда|давай)[,\s]+)*(?:(?:поменяй|измени|замени|поправь|смени|оставь|"
                   r"исправь) (?:только|лишь)|только (?:замени|поменяй|измени|смени|поправь))\b", re.I)
_REDO = re.compile(r"\b(?:нарисуй|перерисуй|переделай|попробуй ещ[её]|пробуй ещ[её]|сгенерируй|"
                   r"повтори|исправь (?:кадр|рисунок|фото)|(?:сделай|давай) (?:новый|новое|ещ[её]))\b", re.I)


_STOP_IMAGE = re.compile(r"^(?:стоп|хватит|отмена|отмени|не надо|не продолжай|передумал)[\s.!…]*$", re.I)


def likeness_feedback(text):
    return bool(_DRIFT.search(text) and (drawing_topic(text) or re.search(
        r"\b(?:канон\w*|на себя|лицо|внешность|(?:тут|здесь|это) (?:немного |совсем |как будто )?не ты|не узнаю тебя)\b",
        text, re.I) or re.fullmatch(r"(?:ты )?не похожа[.!… ]*", text.strip(), re.I)))


def continuation(query: str) -> bool:
    return len(query) <= 320 and bool(_CONTINUE.search(query.strip()) or _FOLLOW.fullmatch(query.strip())
        or _EDIT.search(query.strip()) or drawing.follows(query) or likeness_feedback(query) or
        re.search(r"^(?:пришли|покажи|найди|верни) (?:мне )?(?:то,? что|те же|тот же|ту же)", query.strip(), re.I))


def _other_topic(text):
    return any(t.startswith(":") and t != ":рисунок" for t in _keywords(text))


def _refusal(text):
    return bool(_REFUSE.search(text) or _NO_DRAW.search(text) or _NO_IMAGE.search(text)
                or _CANCEL_GENERATION.search(text) and not re.search(
                    r"\bа (?:сделай |нарисуй )?(?:од|дв|тр|[1-9])", text, re.I))


def drawing_topic(text: str) -> bool:
    return bool(_DRAW.search(text) or drawing.topic(text) and not _other_topic(text) or
                _ARCHIVE.search(text) and re.search(r"рисовала|сгенерировала", text, re.I))


class DrawingPlan:
    def __init__(self, text: str, *, initiative=False, previous="", history=None):
        self.intent = intent.interpret(text)
        text = " ".join(text.casefold().split())
        history = history if history is not None else [{"text": s} for s in previous.splitlines()]
        prior_image = drawing_topic(previous) or any(step.get("received") or step.get("pending") for step in history)
        continuing = bool(previous and continuation(text) and prior_image and not _other_topic(text))
        amount = drawing.requested(text)
        self.feedback = likeness_feedback(text)
        redo = self.feedback and _REDO.search(text)
        explicit_topic = drawing_topic(text)
        self.relevant = explicit_topic or continuing or self.feedback
        self.previous = previous
        self.portrait = None
        self.ordered = bool(_ONE_BY_ONE.search(text) or continuing and _ONE_BY_ONE.search(previous))
        request = _REQUEST_DRAWING.search(text) or continuing
        topic = self.relevant
        self.review_each = bool(continuing and _APPROVAL.search(previous) and drawing.review_each(previous))
        preview = topic and amount and amount.maximum > 1 and drawing.preview(text)
        self.review = bool(topic and _APPROVAL.search(text) or preview or self.review_each)
        create = re.search(r"\b(?:нарисуй|перерисуй|сгенерируй|изобрази|дорисуй)\b", text)
        self.archive = bool(topic and not create and (self.intent.mode == 'history' or _ARCHIVE.search(text)
                            or continuing and _ARCHIVE.search(previous)))
        # Слова предыдущей реплики учитываются только для связанного уточнения.
        refused_before = (continuing and _refusal(previous)
                          and not re.search(r"\b(?:нарисуй|генерируй|сгенерируй|рисуй)\b", text))
        discussion = (continuing and not create and not explicit_topic
                      and (_DISCUSS_DRAWING.search(previous) or _OTHER_OUTPUT.search(previous))
                      and not any(s.get("received") for s in history))
        complaint = ((topic or re.search(r"\b(?:сери[яю]|пачк[уа])\b", text)) and not redo and not create
                     and re.search(r"\b(?:зачем ты|почему ты|я (?:же )?(?:просил|хотел)|опять прислала)\b", text))
        before_first = bool(self.review and re.search(
            r"\b(?:перед (?:перв\w*|кажд\w*)|до (?:перв\w*|начала|генераци\w*))\b", text))
        self.denied = bool(
            self.intent.readonly or before_first or self.archive or _STOP_IMAGE.fullmatch(text) or self.feedback and not redo
            or _refusal(text) or refused_before or discussion or complaint
            or _OTHER_OUTPUT.search(text) and not re.search(
                r"\b(?:нарисуй|дорисуй|перерисуй|изобрази|сгенерируй картин)", text)
            or self.review and not (self.review_each or preview or _FIRST_PREVIEW.search(text))
            or topic and not redo and _DISCUSS_DRAWING.search(text) and not create)
        self.personal = initiative or not (topic and (request or amount or self.ordered))
        # После остановки или смены темы короткое «продолжай» не служит
        # поводом заказать новый кадр от себя.
        if not topic and drawing.resume(text):
            self.denied = True
        self.progress = None
        self.hold = ""
        if amount == drawing.CONFLICT:
            self.hold = "Указанное количество больше предела. Уточни число кадров до заказа."
            self.denied = True
        elif continuing and drawing.continues_series(text, amount):
            self.progress = drawing.previous_series(history)
            amount = self.progress.remaining()
            if self.progress.pending:
                self.hold = "Предыдущий заказ ещё не завершён. Проверь статус, не оплачивай повторно."
            elif (self.progress.done >= self.progress.size.maximum and
                  re.search(r"\b(?:остальн|оставши|доделай)", text)):
                self.hold = "Все заказанные кадры уже получены. Найди их в истории, не генерируй заново."
            if self.hold:
                self.denied = True
        if self.personal or self.review or self.denied:
            amount = drawing.ONE
        self.size = amount or drawing.ONE
        self.minimum, self.maximum = self.size.minimum, self.size.maximum
        self.series = self.maximum > 1
        self.selected = self.minimum if self.minimum == self.maximum else None
        self.used = 0
        self.pending = {}
        self.accepted = {}
        self.waiting = set()
        self.seen = set()

    def guide(self):
        if self.hold:
            return self.hold
        if self.archive:
            return "Запрошен уже существующий файл. Найди его в переписке или архиве. Новую генерацию не запускай."
        if self.denied:
            if self.feedback:
                return ("Сначала разбери замечание о сходстве. Сверь описание и модель с эталоном. "
                        "Новую генерацию без просьбы не запускай.")
            return "В этом ходе генерацию не запускай."
        if self.review_each:
            return "Сделай только следующий кадр и дождись одобрения хозяина."
        if self.review:
            return "Сделай только первый кадр. Покажи его и дождись новой реплики хозяина с одобрением."
        if self.personal:
            return ("По своей инициативе можешь сделать один кадр через generate_image. "
                    "Укажи конкретный повод в purpose. Не запрашивай серию и не вставляй метку до готовности.")
        progress = ""
        if self.progress and 0 < self.progress.done < self.progress.size.maximum:
            size = self.progress.size
            total = f" из {size.maximum}" if size.minimum == size.maximum else ""
            progress = f"Из предыдущей серии получено {self.progress.done}{total}. Доделай только недостающее. "
        if self.maximum == 1:
            return progress + "Нужен один кадр. Не делай дополнительные варианты без новой просьбы."
        size = self.size.describe()
        order = ("Только по одной через generate_image. Дождись результата перед следующим кадром."
                 if self.ordered else
                 "Собери независимые кадры в generate_images. Если нужно, раздели по лимиту вызова.")
        return (progress + size + " " + order + " За вызов максимум 8. Покажи каждый готовый файл. "
                "При частичном результате укажи, сколько готово. Не повторяй оплаченные кадры.")

    def count_problem(self, n, limit=None):
        if self.ordered and self.waiting:
            return "Сначала получи предыдущий кадр через image_gen_status(task_id)."
        if self.selected and self.used + n > self.selected and self.minimum != self.maximum:
            return f"В этой серии уже выбрано {self.selected} кадров. Начато {self.used}. Не расширяй заказ."
        if self.denied or self.used + n > self.maximum or self.ordered and (n > 1 or self.pending):
            return self.guide() + f" Уже начато {self.used}."
        if limit and n > limit:
            return f"Допустимо до {limit} кадров за вызов."
        if not self.ordered:
            available = limit or drawing.BATCH
            needed = (self.selected or self.minimum) - self.used
            if n < needed <= available:
                return self.guide() + f" Уже начато {self.used}. Вызов слишком мал для серии."
            if self.maximum - self.used <= available and not self.size.allows(self.used + n):
                return self.guide() + f" Уже начато {self.used}. Сверь число кадров."
        return ""

    def reserve(self, request, limit=None):
        signatures = request.get("frames")
        purpose = request.get("purpose", "")
        if (not isinstance(signatures, list) or not 1 <= len(signatures) <= 8 or
                not all(isinstance(s, str) and re.fullmatch("[0-9a-f]{64}", s) for s in signatures)):
            raise ValueError("Не удалось проверить список кадров.")
        n = len(signatures)
        if problem := self.count_problem(n, limit):
            raise ValueError(problem)
        if self.personal and (not isinstance(purpose, str) or len(purpose.strip()) < 8
                              or _NO_PURPOSE.fullmatch(purpose.strip())):
            raise ValueError("Сформулируй конкретную связь кадра с текущим разговором в purpose. Без повода не рисуй.")
        if self.portrait and self.portrait.base and any(s not in self.portrait.checked for s in signatures):
            raise ValueError("Описание не прошло сверку с основой до оплаты. Проверь указанные разделы.")
        if len(set(signatures)) != n:
            raise ValueError("Укажи различия между кадрами или разные seed. Одинаковые запросы не отправлены.")
        if self.seen.intersection(signatures):
            raise ValueError("Этот запрос уже отправлялся. Проверь результат через image_gen_status.")
        token = os.urandom(12).hex()
        self.used += n
        if (not self.selected and not self.ordered and self.size.allows(self.used)
                and (not limit or n < limit)):
            self.selected = self.used
        self.seen.update(signatures)
        self.pending[token] = signatures
        return token

    def release(self, token, unused=(), waiting=()):
        signatures = self.pending.pop(token, ())
        for i, signature in enumerate(signatures):
            if i in unused:
                self.used -= 1
                self.seen.discard(signature)
        if not self.used and self.minimum != self.maximum:
            self.selected = None
        if signatures:
            self.waiting.update(job for job in waiting if isinstance(job, str))
