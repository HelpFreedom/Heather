"""Подтверждение конкретных действий и локальная диагностика без сохранения ответов инструментов."""
from __future__ import annotations

from collections import Counter
import json
import math
import re
import time

from . import claims, frame_spec, journal, modules, polish

_ACTIONS = {
    "mcp__mod_heather_timers__set_timer": "timer",
    "mcp__mod_music_player__music_play": "music",
    "mcp__mod_music_player__music_resume": "music",
    "mcp__mod_music_player__playlist_play": "music",
    "mcp__mod_image_gen__generate_image": "image",
    "mcp__mod_image_gen__generate_images": "image",
    "mcp__heather__send_file": "file",
    "mcp__mod_ad_calendar__ad_add": "calendar",
    "mcp__mod_deep_research__research_start": "research",
}
_LABELS = {"timer": "таймер", "music": "музыка", "image": "генерация", "file": "вложение",
           "calendar": "календарь", "research": "запуск исследования"}
_CLAIMS = {
    "timer": r"(?:(?:по|у)?ставила|завела|создала)\s+(?:тебе\s+)?(?:таймер|напоминание|будильник)|"
             r"(?:таймер|будильник|напоминание)\s+(?:(?:на|через|к)\s+[\w:,.\- ]{1,40}?\s+)?"
             r"(?<!не )(?:(?:я|уже)\s+)*(?:установлен[оа]?|завед[её]н[оа]?|поставлен[оа]?|поставила|завела|установила)",
    "music": r"(?:включила|запустила|поставила)\s+(?:тебе\s+)?(?:музыку|песню|радио|трек|плейлист)|"
             r"(?:музыку|трек|плейлист|радио)\s+(?:уже\s+)?(?:включила|запустила)",
    "calendar": r"(?:внесла|добавила|записала)\s+(?:тебе\s+)?(?:рекламу\s+)?в\s+календарь",
    "research": r"(?:запустила|начала)\s+(?:глубокое\s+)?исследование",
    "image": r"(?:нарисовала|сгенерировала)(?=\s*(?:[.!…]|$)|\s+(?:тебе\s+)?(?:картинк|кадр|изображени|портрет|рисунок))|"
             r"(?:картинк[аи]|кадр[ы]?|изображени[ея])\s+готов[аыо]?",
    "file": r"(?:прикрепила|отправила|приложила)\s+(?:тебе\s+)?(?:файл|документ|вложение)|"
            r"(?:файл|документ|вложение)\s+(?:уже\s+)?(?:отправила|прикрепила|приложила)",
    "wallpaper": r"(?:установила|поменяла|обновила|сменила)\s+(?:тебе\s+)?обои",
}
_MINUTES = re.compile(r"\b(?:на|через)\s+([0-9]{1,4}(?:[.,][0-9]{1,5})?)\s*(минут\w*|мин|час\w*)\b", re.I)
_CLAIM = re.compile(r"(?:^|(?<=[.!?…\n]))(?P<space>[ \t]*)"
                    r"(?:(?:готово|сделано|вс[её]|хорошо|да)[,.!:—–\s]+)?(?:я\s+)?(?:уже\s+)?(?:"
                    + "|".join(f"(?P<{key}>{pattern})" for key, pattern in _CLAIMS.items())
                    + r")\b(?:[^.!?…\n\[\]]|\.(?=\d))*(?:[.!…]+|(?=\n|$))", re.I)
_UNCONFIRMED = {"timer": "Установка таймера не подтверждена.", "music": "Включение музыки не подтверждено.",
                "wallpaper": "Смена обоев не подтверждена.",
                "calendar": "Запись в календаре не подтверждена.", "research": "Запуск исследования не подтверждён.",
                "image": "Готового изображения пока нет.", "file": "Отправка файла не подтверждена."}


class Evidence:
    """Отдельная попытка на tool_use_id. События начала, полных аргументов и итога объединяются."""

    def __init__(self, log=None, turn="", mid=None, specs=None):
        self.log, self.turn, self.mid = log, turn, mid
        self.specs = specs or {}
        self.calls = {}
        self.counts = {}
        self.frames = {}
        self.orders = {}
        self.received = {}
        self.minutes = {}
        self.details = {}
        self.files = {}
        self.operations = {}
        self.remembered = False
        self.local_hold = self.image_reserved = self.moderated = False
        self.portrait = None

    def register_image(self, job, signatures):
        if not self.log or not signatures:
            return
        signature = tuple(signatures)
        self.orders[job] = signature
        if key := self.frames.get(signature):
            return self.turn, key, len(signature)

    def _image_input(self, key, args):
        images = args.get("images", [args])
        if isinstance(images, str):
            try:
                images = json.loads(images)
            except ValueError:
                return
        if not isinstance(images, list) or not 1 <= len(images) <= 8 or not all(isinstance(i, dict) for i in images):
            return
        self.counts[key] = len(images)
        frames = frame_spec.frames(args)
        if not frames:
            return
        sig = tuple(i["signature"] for i in frames)
        self.frames[sig] = key

    @property
    def state(self):
        grouped = {}
        # Не смешиваем отказ до отправки и состоявшийся заказ. Неопределённый
        # платный результат по-прежнему требует проверки даже после успешного кадра.
        local = False
        for key, (_, action, status) in self.calls.items():
            if action == "image" and self.details.get(key) == journal.LOCAL_HOLD:
                local = True
                continue
            grouped.setdefault(action, set()).add(status)
        if local:
            grouped.setdefault("image", {"failed"})
        return {action: next(iter(statuses)) if len(statuses) == 1 else "partial"
                for action, statuses in grouped.items()}

    def effects(self):
        return {action for name, action, _ in self.calls.values()
                if action in _CLAIMS or self.specs.get(name, {}).get("effect") in {"local", "external", "paid"}}

    @property
    def blocking(self):
        return bool(self.effects() or any(op in ("memory", "edit") for op in self.operations.values()))

    @property
    def uncertain(self):
        state = self.state
        return any(state[action] in {"unknown", "partial", "waiting"} for action in self.effects())

    @property
    def failed_action(self):
        state = self.state
        return any(state[action] == "failed" for action in self.effects())

    def observe(self, event):
        name = event.get("name", "")
        spec = self.specs.get(name, {})
        action = _ACTIONS.get(name) or spec.get("action")
        if name == "mcp__mod_image_gen__image_gen_status" and event.get("image_names"):
            action = "image"
        if not action:
            if not name or not self.log and not claims.tracked(name):
                return
            action = "other"
        started = event["kind"] == "tool"
        key = event.get("id")
        if not isinstance(key, str) or not key:
            if started and not event.get("final"):
                return  # предварительное событие без id, дождёмся полного блока
            key = next((k for k, row in self.calls.items() if row == (name, action, "started")), None)
            key = key or f"local-{len(self.calls)}"
        previous = self.calls.get(key)
        if previous and (previous[0] != name or previous[2] != "started"):
            return
        if started:
            args = event.get("input") or {}
            if isinstance(args, dict) and (op := claims.operation(name, args, spec)):
                self.operations[key] = op
            if action == "image" and isinstance(args, dict):
                self._image_input(key, args)
            if action == "timer" and isinstance(args, dict):
                raw = str(args.get("in_minutes", "")).strip()
                if re.fullmatch(r"[0-9]{1,4}(?:[.,][0-9]{1,6})?", raw):
                    self.minutes[key] = float(raw.replace(",", "."))
            if name.endswith("__finish_wake") and isinstance(args, dict):
                if "done" in args:
                    self.details[key] = "Итог поручения" if args["done"] else "Запланирован следующий шаг"
                elif type(args.get("silent")) is bool:
                    self.details[key] = "Без сообщения" if args["silent"] else "Выбрано сообщение в чат"
            if key in self.minutes:
                self.details[key] = f"Запрошено {self.minutes[key]:g} мин."
            status = "started"
        elif event.get("error"):
            status = "failed"
            if action == "image":
                note = str(event.get("text") or "").casefold()
                if any(s in note for s in ("локальная проверка до отправки", "платный запрос не отправлен",
                                            "пачка не отправлена")):
                    self.local_hold = True
                    self.details[key] = journal.LOCAL_HOLD
                elif self.image_reserved and "модерация отклонила" in note:
                    self.moderated = True
                    self.details[key] = journal.MODERATED
        elif spec.get("confirm") == "accepted" or action == "research":
            status = "accepted"
        elif action == "image" or spec.get("confirm") == "image":
            count = len(set(event.get("image_names") or []))
            self.received[key] = count
            self.files[key] = list(dict.fromkeys(event.get("image_names") or []))[:8]
            status = ("ok" if count >= self.counts.get(key, 1) else "partial" if count else "unknown")
        else:
            status = "ok"
        self._record(key, name, action, status)

    def _record(self, key, name, action, status):
        if self.log:
            self.log.attempt(self.turn, key, self.mid, name, action, status)
            if (key in self.details or key in self.counts) and hasattr(self.log, "describe"):
                self.log.describe(self.turn, key, self.details.get(key, ""), self.counts.get(key, 0),
                                  self.received.get(key, 0))
        self.calls[key] = (name, action, status)

    def verify_files(self):
        from . import visual
        if self.portrait:
            self.portrait.verify([file for names in self.files.values() for file in names])
        if self.log and hasattr(self.log, "verified"):
            for key, names in self.files.items():
                for name in names:
                    note = visual.inspect(name)
                    if self.portrait and self.portrait.base and self.portrait.result:
                        note += "\n" + self.portrait.describe(self.portrait.result)
                    self.log.verified(note, turn=self.turn, call=key)

    def track_delivery(self, goal, plan, attached):
        if not self.mid or not hasattr(self.log, "expect_delivery"):
            return
        # Автозакрытие только для простой выдачи. Остальные поручения не перезапускаем.
        count = sum(self.counts.values())
        simple = (re.fullmatch(r"\s*(?:пожалуйста,?\s+)?(?:нарисуй|изобрази|сгенерируй|сделай картинк[уи])\s+"
                               r"[^.!?;\n]{1,180}[.!]?\s*", goal, re.I)
                  and not re.search(r"\b(?:и|или|а|затем|потом|после|если|когда|чтобы|сначала|далее)\b", goal, re.I)
                  and not plan.review and not plan.personal and not plan.denied
                  and self.effects() == {"image"} and count == plan.maximum
                  and count == attached + len(plan.waiting))
        self.log.expect_delivery(self.mid, self.turn, bool(simple), count or len(plan.waiting))

    def finish(self, waiting=False):
        linked = set()
        if self.log and isinstance(waiting, set):
            for job in waiting:
                signatures = self.orders.get(job)
                key = self.frames.get(signatures)
                if key:
                    self.log.image_progress(job, self.turn, key, len(signatures), self.received.get(key, 0))
                    linked.add(key)
        for key, (name, action, status) in list(self.calls.items()):
            pending = key in linked or (waiting and not linked and sum(
                item[1] == "image" for item in self.calls.values()) == 1)
            if action == "image" and pending and status in ("failed", "unknown", "started"):
                self._record(key, name, action, "waiting")
            elif status == "started":
                self._record(key, name, action, "unknown")

    def check(self, text: str, *, waiting=False) -> str:
        protected = [(m.start(), m.end()) for m in polish._LITERALS.finditer(text)]
        state = self.state
        if (self.failed_action or self.uncertain) and re.fullmatch(
                r"(?:готово|сделано|вс[её] готово)[.!… ]*", text.strip(), re.I):
            if len(self.effects()) == 1:
                action = next(iter(self.effects()))
                if action == "image" and waiting:
                    return "Картинка ещё в работе. Пришлю результат отдельно."
                return _UNCONFIRMED.get(action, "Результат действия не подтверждён.")
            return "Подтвердились не все действия."

        def replace(m):
            kind = m.lastgroup
            if (any(start <= m.start(kind) < end for start, end in protected)
                    or re.search(r"\bне\s+(?:поставила|завела|установила|поставлен\w*|установлен\w*)\b", m[0], re.I)
                    or re.search(r"\b(?:раньше|вчера|тогда|позавчера|в прошлый раз|во сне|в рассказе)\b", m[0], re.I)):
                return m[0]
            if state.get(kind) == "ok" or (kind == "research" and state.get(kind) == "accepted"):
                if (kind == "timer" and len(self.minutes) == 1
                        and sum(row[1] == "timer" for row in self.calls.values()) == 1
                        and (duration := _MINUTES.search(m[0]))):
                    actual = next(iter(self.minutes.values()))
                    claimed = float(duration[1].replace(",", ".")) * (60 if duration[2].lower().startswith("час") else 1)
                    if not math.isclose(actual, claimed):
                        minutes = str(int(actual)) if actual.is_integer() else str(actual).replace(".", ",")
                        return m["space"] + f"Таймер поставлен на {minutes} мин."
                return m[0]
            if kind == "image" and waiting:
                return m["space"] + "Часть заказа ещё в работе. Пришлю результат отдельно." if (
                    state.get(kind) == "partial") else m["space"] + "Картинка ещё в работе. Пришлю её отдельно, когда будет готова."
            if state.get(kind) == "partial":
                return m["space"] + "Подтвердилась только часть действий."
            return m["space"] + _UNCONFIRMED[kind]

        return claims.check(_CLAIM.sub(replace, text), self)


def health(core) -> str:
    """Только состояние. Не запускает браузер, сеть, модели или проверочные заказы."""
    now = time.time()
    rows = modules.installed()
    enabled = [m for m in rows if m.get("enabled")]
    broken = [m["name"] for m in rows if m.get("error")]
    sensors = getattr(core, "sensors", None)
    offline = [m["name"] for m in enabled if not m.get("error") and m["manifest"].get("sensor")
               and m["name"] not in getattr(sensors, "procs", {})]
    counts = Counter(x["stage"] for x in core.store.pending_replies())
    pending = core.store.image_counts()
    lines = [f"Модулей включено {len(enabled)} из {len(rows)}.",
             f"Реплик в очереди {counts['queued']}, в обработке {counts['started'] + counts['tool']}.",
             f"Картинок в ожидании {pending[0]}, ждут подтверждения доставки {pending[1]}.",
             "Уведомления на компьютере " + ("приглушены для телефона." if core._phone_conversation() else "разрешены.")]
    if broken:
        lines.append("Модули с ошибкой загрузки — " + ", ".join(broken))
    if offline:
        lines.append("Датчики без активного процесса — " + ", ".join(offline))
    work = getattr(core.store, "work", None)
    outcomes = Counter(work.action_counts(now - 86400) if work else {})
    # У старых версий нет журнала попыток. Не дублируем их события там, где уже есть журнал.
    tracked = {action for action, _ in outcomes}
    for data in core.store.check_events("action_check", now - 86400):
        if data.get("action") in _LABELS and data["action"] not in tracked:
            outcomes[data["action"], data.get("state")] += 1
    for key, label in _LABELS.items():
        checked = sum(n for (name, _), n in outcomes.items() if key == name)
        if checked:
            confirmed = outcomes[key, "ok"] + outcomes[key, "accepted"]
            lines.append(f"За сутки, {label} — подтверждено {confirmed} из {checked} вызовов.")
    return "\n".join(lines)
