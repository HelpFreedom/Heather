"""Сверка с отмеченным в памяти эталоном. Сами изображения и тексты описаний остаются на диске."""
from __future__ import annotations

import json
from pathlib import Path
import re

from . import behavior_rules, config, frame_spec

_SELF = re.compile(r"\b(?:себя|селфи|сфотографируйся|автопортрет|(?:нарисуй|изобрази|портрет) хизер|твой портрет|тво[её] фото|твою фотографию|"
                   r"сво[её] фото|свою фотографию|свой портрет|фото (?:тебя|с тобой)|"
                   r"покажи(?: мне)? как ты выглядишь|по канону)\b", re.I)
_ONLY = re.compile(r"\b(?:(?:измени|поменяй|замени|поправь|смени|исправь|добавь|убери|оставь) "
                   r"(?:только|лишь)|только (?:измени|замени|смени|поменяй|поправь)|"
                   r"остальное (?:не трогай|не меняй|оставь)|ничего (?:больше )?не меняй)\b", re.I)
_DIFFERENT = re.compile(r"\b(?:измени внешность|(?:сделай|попробуй|придумай) (?:другое лицо|новый образ|другой образ)|"
                        r"отойд[иё] от канона|без канона|поэкспериментируй с внешностью)\b", re.I)
_FIELDS = {"pose": r"поз[ауые]|жест|положени", "clothing": r"одежд|обув|плать|сапог|ботфорт|куртк|шарф|рубаш|шляп",
           "scene": r"сцен|фон|свет|место|обстановк|освещени", "style": r"стил",
           "subject": r"лицо|внешност|прич[её]ск|волос|глаз", "model": "модел", "aspect": "пропорц|формат"}
_NAME = re.compile(r"\d{8}-\d{6}-[a-zA-Z0-9_-]{1,32}\.(?:png|webp|jpe?g)")
_REFERENCE = re.compile(r"(?im)^\**эталон (?:одетого )?канона\b[^\n]{0,220}?[\x60(]"
                        r"(media/[\w./-]{1,220}\.(?:png|webp|jpe?g|json))[\x60)]")


def _read(home, relative, limit):
    path = home / relative
    if path.resolve(strict=True) != path or not path.is_relative_to(home) or not path.is_file():
        raise ValueError
    with path.open("rb") as f:
        data = f.read(limit + 1)
    if len(data) > limit:
        raise ValueError
    return data.decode("utf8")


def metadata(home, relative):
    if relative.is_absolute() or ".." in relative.parts:
        return {}
    try:
        doc = json.loads(_read(home, relative.with_suffix(".json"), 65536))
        if (not isinstance(doc, dict) or not isinstance(doc.get("prompt"), str)
                or not isinstance(doc.get("model"), str) or not doc.get("model")
                or doc.get("file") != relative.name):
            return {}
        return frame_spec.fingerprint(doc)
    except (OSError, ValueError, RuntimeError, RecursionError):
        return {}


def generated(home, name):
    return metadata(home, Path("tmp/gen") / name) if isinstance(name, str) and _NAME.fullmatch(name) else {}


def reference(home):
    try:
        notes = _read(home, "memory/image-prompts.md", 512000)
        for m in _REFERENCE.finditer(notes):
            path = Path(m[1])
            if path.suffix == ".json":
                path = path.with_suffix(".png")
            spec = metadata(home, path)
            if spec.get("identity"):
                return str(path.with_suffix(".json")), spec
    except (OSError, ValueError, RuntimeError):
        pass
    return "", {}


def summary(base, actual, *, previous=False):
    fields = frame_spec.changes(base, actual)
    if fields is None:
        return "Точное сравнение описаний недоступно."
    source = "предыдущим кадром" if previous else "эталоном"
    if not fields:
        return f"Описание и параметры совпадают с {source}."
    diff = ", ".join("регистр или пробелы в описании внешности"
                     if f == "subject" and base.get("identity") and base["identity"] == actual.get("identity")
                     else frame_spec.LABELS[f] for f in fields)
    model = " Модель та же." if "model" not in fields else ""
    return f"По сравнению с {source} в запросе есть отличия ({diff})." + model


class Portrait:
    def __init__(self, query, chain=(), home=None, *, use_reference=True):
        self.home = home or config.HOME
        steps = [s["text"] for s in chain] + [query]
        self.path, self.reference = reference(self.home) if use_reference else ("", {})
        self.last = {}
        self.last_name = ""
        for row in reversed(chain):
            if row["frames"]:
                if len(row["frames"]) == 1:
                    self.last_name = row["frames"][0]
                    self.last = generated(self.home, self.last_name)
                break
        self.feedback = any(behavior_rules.likeness_feedback(s) for s in steps)
        self.experiment = bool(_DIFFERENT.search(query) or not self.feedback and _DIFFERENT.search(steps[0]))
        self.keep_identity = any(re.search(r"\b(?:не меняй (?:лицо|внешность)|строго по канону)\b", s, re.I)
                                 for s in steps)
        edit = next((s for s in reversed(steps) if _ONLY.search(s)), "")
        self.only = bool(edit)
        target = edit[_ONLY.search(edit).end():] if edit else ""
        self.field = next((k for k, pat in _FIELDS.items() if re.search(r"\b(?:" + pat + ")", target, re.I)), "")
        self.base = self.reference
        self.base_path = self.path
        if edit and self.last and not self.feedback and not re.search("эталон|канон", edit, re.I):
            self.base = self.last
            self.base_path = "tmp/gen/" + str(Path(self.last_name).with_suffix(".json"))
        self.previous = self.base_path != self.path
        self.checked = set()
        self.result = {}
        self.default = ""
        try:
            cfg = json.loads(_read(self.home, "modules/image-gen/config.json", 65536))
            if isinstance(cfg, dict) and isinstance(cfg.get("model"), str):
                self.default = frame_spec.digest(cfg["model"])
        except (ValueError, OSError, RuntimeError):
            pass

    def hint(self):
        if not self.base:
            return "Эталон с описанием не найден. Не заявляй о совпадении, уточни основу точной правки."
        if self.previous and not self.base.get("order"):
            return (f"Основа точечной правки — {self.base_path}. В описании нет разделов. "
                    "Внеси минимальную замену в исходный текст, сохрани параметры. "
                    "Программа не может подтвердить точность замены.")
        if self.previous:
            return (f"Основа точечной правки — {self.base_path}. Измени лишь запрошенную деталь. "
                    "Сохрани остальные разделы и параметры дословно.")
        parts = [f"Проверенный источник внешности — {self.base_path}. Прочитай JSON перед правкой. "
                 "Сохрани Subject дословно и оставь заголовки разделов. "
                 "Образ допускает осознанный эксперимент, укажи его причину в experiment. "
                 "Одежда, свет, поза и окружение свободны в пределах просьбы."]
        if self.only:
            parts.append("Измени лишь запрошенную деталь. Сохрани остальные разделы и параметры дословно.")
        if self.feedback:
            parts.append(summary(self.reference, self.last))
            parts.append("При повторе вернись к эталону и меняй по одному признаку. "
                         "Сравнение запроса не подтверждает сходство лица на картинке.")
        return " ".join(parts)

    def check(self, frames, experiment=False):
        if not self.base:
            return "Нет основы для точечной правки. Уточни, какой кадр взять." if self.only else ""
        for actual in frames:
            if not isinstance(actual, dict) or not isinstance(actual.get("signature"), str):
                return "Не удалось сверить описание до отправки."
            if not actual.get("model"):
                actual = dict(actual, model=self.default)
            diff = frame_spec.changes(self.base, actual)
            if self.keep_identity and self.base.get("identity") != actual.get("identity"):
                return "Хозяин попросил сохранить внешность. Верни раздел Subject из " + self.base_path
            if self.only:
                if self.previous and not self.base.get("order") and self.field not in ("model", "aspect", "seed"):
                    # У обычного рисунка без размеченных частей доказуемы только параметры.
                    if actual.get("prompt") == self.base.get("prompt") or any(
                            actual.get(k) != self.base.get(k) for k in ("model", "aspect", "seed")):
                        return "Для точечной правки сохрани модель, пропорции и зерно. Исправь только описание."
                elif diff is None or len(diff) != 1 or self.field and self.field not in diff:
                    return ("Запрошена одна правка. Сохрани прочие разделы и параметры из " + self.base_path
                            + ". " + summary(self.base, actual, previous=self.previous))
            elif not self.experiment and not experiment:
                if self.base.get("identity") != actual.get("identity"):
                    return ("Изменилось описание внешности. Верни раздел Subject из " + self.base_path
                            + " или объясни осознанную смену образа в experiment.")
                if self.feedback and (diff is None or len(diff) > 1):
                    return ("После замечания о сходстве измени один признак от эталона. "
                            + summary(self.base, actual) + " Для осознанного эксперимента укажи причину.")
            self.checked.add(actual["signature"])
        return ""

    def describe(self, spec):
        return summary(self.base, spec, previous=self.previous)

    def verify(self, names):
        self.result = generated(self.home, names[0]) if len(names) == 1 else {}


def prepare(query, plan, chain, home=None):
    if not plan.relevant:
        return None
    if plan.feedback or any(_SELF.search(s) or behavior_rules.likeness_feedback(s) for s in (plan.previous, query)):
        return Portrait(query, chain, home)
    if chain and _ONLY.search(query):
        return Portrait(query, chain, home, use_reference=False)
