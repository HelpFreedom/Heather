"""Проверка явных расхождений с текущей просьбой. Никогда не выдаёт разрешений."""
from __future__ import annotations
import math
import re

from . import journal, outcomes, polish, portrait

_TIMER = re.compile(r"\b(?:поставь|заведи|установи|запусти|сделай)\s+(?:мне\s+)?таймер\b", re.I)
_NEGATIVE = {
    "music": r"\b(?:музыку\s+не\s+(?:включай|запускай)|не\s+(?:включай|запускай)\s+(?:пока\s+)?музыку)\b",
    "timer": r"\b(?:таймер\s+не\s+(?:ставь|заводи)|не\s+(?:ставь|заводи)\s+(?:пока\s+)?таймер)\b",
    "research": r"\bне\s+запускай\s+(?:глубокое\s+)?исследование\b",
    "file": r"\bне\s+(?:присылай|отправляй|прикрепляй)\s+файл\b",
}


def requested_minutes(text):
    if not _TIMER.search(text) or re.search(r"\b(?:или|вместо|потом|ещ[её]|второй|кажд\w*)\b", text, re.I):
        return None
    amounts = list(outcomes._MINUTES.finditer(text))
    if len(amounts) != 1 or re.search(r"\b(?:час\w*|минут\w*|мин)\s+(?:и\s+)?\d", text, re.I):
        return None
    m = amounts[0]
    return float(m[1].replace(",", ".")) * (60 if m[2].lower().startswith("час") else 1)


class Decision:
    def __init__(self, query, plan, evidence):
        self.query = polish._LITERALS.sub(" ", query[:6000])
        self.plan = plan
        self.evidence = evidence
        self.duration = requested_minutes(self.query)
        self.holds = set()
        self.hinted = set()
        self.evidence.portrait = plan.portrait
        if plan.previous and not self.duration and not outcomes._MINUTES.search(self.query):
            self.duration = requested_minutes(plan.previous.splitlines()[0])

    def hints(self, name, registry, store):
        if (not isinstance(name, str) or len(name) > 180 or name in self.hinted
                or not name.startswith(("mcp__mod_", "mcp__heather__"))):
            return ""
        self.hinted.add(name)
        spec = self.evidence.specs.get(name, {})
        action = outcomes._ACTIONS.get(name) or spec.get("action")
        return journal.tool_context(store, registry, name, action, spec, self.evidence.mid)

    def before(self, name, minutes=None, *, request=None, batch_limit=None):
        if not isinstance(name, str) or len(name) > 180:
            return ""
        action = outcomes._ACTIONS.get(name) or self.evidence.specs.get(name, {}).get("action")
        reason = ""
        effect = self.evidence.specs.get(name, {}).get("effect")
        # Получение уже оплаченного кадра сохраняет файл локально, нового заказа нет.
        status = name == "mcp__mod_image_gen__image_gen_status" and self.plan.intent.mode == "status"
        if self.plan.intent.readonly and not status and (
                name in outcomes._ACTIONS or effect in ("paid", "external", "local")):
            reason = self.plan.intent.hint
        elif action in _NEGATIVE and re.search(_NEGATIVE[action], self.query + "\n" + self.plan.previous, re.I):
            reason = "В этой реплике есть прямое указание не выполнять действие. Уточни противоречие."
        elif action == "image" and name.endswith(("__generate_image", "__generate_images")):
            if self.plan.denied:
                reason = self.plan.guide()
            elif request:
                frames = request.get("frames")
                if isinstance(frames, list) and 1 <= len(frames) <= 8:
                    reason = self.plan.count_problem(len(frames), batch_limit)
                if not reason and not self.plan.portrait and request.get("portrait") is True:
                    self.plan.portrait = self.evidence.portrait = portrait.Portrait(self.query)
                if not reason and self.plan.portrait:
                    if isinstance(frames, list) and 1 <= len(frames) <= 8:
                        reason = self.plan.portrait.check(frames, request.get("experiment") is True)
                    else:
                        reason = "Не удалось сверить кадры до оплаты. Проверь описания."
        elif action == "timer" and name.endswith("__set_timer") and self.duration is not None:
            try:
                value = float(str(minutes).replace(",", "."))
            except (ValueError, OverflowError):
                return ""
            if not math.isclose(self.duration, value):
                reason = f"В просьбе таймер на {self.duration:g} мин. Сверь длительность до запуска."
        if reason:
            self.holds.add(action)
            if action == "image":
                self.evidence.local_hold = True
        return reason

    def series_files(self):
        # Статус старого заказа и вложения из других инструментов сюда не входят.
        return list(dict.fromkeys(file for key, files in self.evidence.files.items()
                                  if key in self.evidence.counts for file in files))

    def show_series(self):
        return self.plan.series and not self.plan.denied and not re.search(
            r"\b(?:не (?:показывай|прикрепляй|присылай|отправляй|выводи)|"
            r"(?:покажи|пришли|отправь) (?:мне )?(?:только |лишь )(?!все\b))", self.query, re.I)

    def series_result(self, text):
        """Не выдавать успешный одиночный вызов за завершение всей серии."""
        if not self.plan.series:
            return text
        ev = self.evidence
        names = self.series_files()
        target = self.plan.selected or self.plan.minimum
        if len(names) >= target or not (names or self.plan.used or ev.local_hold):
            return text
        if self.plan.selected:
            status = f"Получила {len(names)} из {target}." if names else f"Готовых кадров пока нет (0 из {target})."
        else:
            status = f"Серия пока не готова. Получено кадров — {len(names)}."
        if self.plan.waiting:
            status += f" Ещё в работе — {len(self.plan.waiting)}."
        # Сохранить метки готовых изображений и объяснение частичного результата.
        text = re.sub(r"^(?:вс[её] (?:кадры |картинки )?готов[оы]|серия готова|готово|сделано)"
                      r"[!.… ]*(?=$|\n|\[img:)", "", text.strip(), flags=re.I)
        if re.search(rf"\b{len(names)} из {target}\b", text):
            return text
        return (status + "\n" + text).strip()

    def discrepancy(self):
        ev = self.evidence
        if self.duration is not None and len(ev.minutes) == 1 and ev.state.get("timer") == "ok":
            actual = next(iter(ev.minutes.values()))
            if not math.isclose(self.duration, actual):
                return (f"Таймер установлен на {actual:g} мин. В просьбе было {self.duration:g} мин. "
                        "Нужна проверка, второй таймер не ставила.")
        return ""
