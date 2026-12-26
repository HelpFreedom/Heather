"""Окно настроек: что в нём показать и как применить изменение.

Настройки двух видов:
  * её программы — значения из state/prefs.json (config.DEFAULT_PREFS); описаны здесь, в PREFS;
  * модулей — каждый модуль сам объявляет свои настройки в manifest.json, ключ "settings":

      "settings": [{"key": "daily_max", "file": "config.json", "title": "Поисков в сутки",
                    "about": "Сколько раз в день она может запустить поиск в сети.",
                    "type": "int", "min": 0, "max": 20, "step": 1, "unit": "в сутки",
                    "default": 3, "also": ["второй_ключ_с_тем_же_значением"]}]

    type: int | float | bool | time ("ЧЧ:ММ"). file — JSON-файл в папке модуля ("config.json"
    или "state/config.json"), key — ключ в нём. Новый модуль с таким разделом появляется в окне
    сам, без правок программы.

Значение модуля пишется в его файл и запоминается в prefs (module_overrides): файл config.json в
корне модуля заменяется при обновлении модуля, поэтому после установки и при запуске программа
возвращает туда выбор хозяина (reapply). Менять настройки может только окно на компьютере.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path

from . import config, modules

log = logging.getLogger("heather.settings")

GROUPS = [
    ("first", "Она пишет первой", "Как часто она сама начинает разговор и откуда берёт поводы."),
    ("followup", "Дописки", "После паузы в разговоре она может сама добавить одну-две фразы в ту же "
                            "тему, как человек в переписке. Если сказать нечего — молчит."),
    ("auto", "Авторежим", "Она сама ведёт дело по шагам: ты пишешь, что сделать, и следишь за "
                          "журналом её действий в чате. Включается кнопкой в строке сообщения."),
    ("away", "Когда тебя нет", "Что программа делает сама, пока тебя нет за компьютером."),
    ("memory", "Память и расход", "Сессии разговора, место на диске и расход токенов."),
    ("sound", "Звук", "Громкость её голоса и звонка."),
    ("modules", "Модули", "Лимиты её модулей. Действуют сразу; обновление модуля их не сбрасывает."),
    ("phone", "Телефон", "Приложение «Хизер» на телефоне: сопряжение и связь."),
]

PREFS = [
    dict(key="memory_engine", group="memory", type="bool",
         title="Адаптивный поиск памяти",
         about="Использовать новые правила поиска и выбора фрагментов. Выключатель возвращает прежний поиск."),
    dict(key="memory_deep", group="memory", type="bool",
         title="Глубокий поиск Qwen",
         about="Нужны проверенные локальные веса и llama-server. Индекс обновляется в свободное время."),
    dict(key="memory_rerank", group="memory", type="bool",
         title="Повторное ранжирование",
         about="Локальный ранжировщик уточняет короткий список воспоминаний на сложных запросах."),
    dict(key="memory_graph_search", group="memory", type="bool",
         title="Связанные записи в поиске",
         about="Учитывать один переход по проверенным связям в глубоком поиске."),
    dict(key="memory_consolidation", group="memory", type="bool",
         title="Консолидация памяти",
         about="Сравнивать записи по расписанию. Публичные уроки проверяются в пределах бюджета Study."),
    dict(key="memory_meta_learning", group="memory", type="bool",
         title="Измерение качества памяти",
         about="Хранить локальные числовые метрики и проверять предложения на тестовом наборе."),
    dict(key="initiative_limit", group="first", type="int", min=1, max=config.MAX_DAILY_CONTACTS,
         step=1, unit="раз в день", title="Инициатива и дополнения вместе",
         about="Общий предел до местной полуночи. Ответы на твои сообщения, результаты поручений, "
               "таймеры и заказанные напоминания сюда не входят."),
    dict(key="pulse_minutes", group="first", type="int", min=10, max=90, step=1, unit="мин",
         title="Как часто она проверяет, есть ли повод написать",
         about="Раз в столько минут быстрая модель смотрит, чем ты занят, и решает, будить ли её. "
               "Меньше — пишет чаще и расход чуть выше; больше — реже."),
    dict(key="return_note_minutes", group="first", type="int", min=15, max=240, step=5, unit="мин",
         title="Через сколько минут отсутствия твоё возвращение — повод",
         about="Если тебя не было дольше, она может встретить тебя, когда вернёшься."),
    dict(key="bubble_minutes", group="first", type="int", min=1, max=30, step=1, unit="мин",
         title="Сколько висит её сообщение-пузырь",
         about="Без ответа пузырь сворачивается в счётчик на иконке в трее."),
    dict(key="followup", group="followup", type="bool",
         title="Дописки включены",
         about="Ты замолчал посреди разговора — через несколько минут она может дописать мысль, "
               "которая пришла ей позже. Новая тема и напоминания сюда не относятся."),
    dict(key="followup_mute_today", group="followup", type="bool", virtual=True,
         title="Не писать дописки сегодня",
         about="Выключает дописки до конца сегодняшнего дня. Завтра включатся сами."),
    dict(key="followup_min_minutes", group="followup", type="int", min=1, max=30, step=1, unit="мин",
         title="Самая ранняя дописка — через",
         about="Раньше этого времени после последней реплики она не допишет."),
    dict(key="followup_max_minutes", group="followup", type="int", min=3, max=90, step=1, unit="мин",
         title="Самая поздняя дописка — через",
         about="Время каждый раз случайное: чаще ближе к началу этого промежутка, иногда к концу. "
               "Так дописки не приходят по расписанию."),
    dict(key="followup_per_hour", group="followup", type="int", min=1, max=10, step=1, unit="в час",
         title="Не больше дописок в час",
         about="Верхняя граница. В голосовом разговоре действует половина."),
    dict(key="followup_per_day", group="followup", type="int", min=1, max=config.MAX_DAILY_CONTACTS,
         step=1, unit="в день", title="Не больше дописок в день",
         about="Дописки входят в общий предел из раздела «Она пишет первой». "
               "Здесь можно дополнительно ограничить их число. После 👎 сутки действует половина."),
    dict(key="followup_max_row", group="followup", type="int", min=1, max=3, step=1, unit="подряд",
         title="Сколько дописок подряд без твоего ответа",
         about="Не ответил на столько дописок — она ждёт твоего сообщения и больше не дописывает."),
    dict(key="followup_quiet_from", group="followup", type="time",
         title="Тихие часы: с",
         about="В тихие часы дописок нет совсем."),
    dict(key="followup_quiet_to", group="followup", type="time",
         title="Тихие часы: до",
         about="Одинаковое время «с» и «до» — тихих часов нет."),
    dict(key="followup_voice", group="followup", type="bool",
         title="Дописывать в голосовом разговоре",
         about="Вслух, одной короткой фразой и вдвое реже. В режиме «голос и текст» дописка звучит "
               "голосом всегда, в «только текст» приходит текстом, в «тишине» дописок нет."),
    dict(key="followup_walk", group="followup", type="bool",
         title="Дописывать на прогулке",
         about="По умолчанию выключено, чтобы не перебивать тебя на ходу."),
    dict(key="study_enabled", group="auto", type="bool", virtual=True,
         title="Фоновое самообучение",
         about="Продолжить работу по заданной тобой теме. Чтобы задать тему, напиши в чате "
               "«Приступай к самообучению по теме …» или укажи её в heather-ctl study on."),
    dict(key="study_browser_vision", group="auto", type="bool",
         title="Снимки страниц при самообучении",
         about="Хизер может смотреть снимки своей вкладки Firefox, если нужно разобраться в интерфейсе "
               "и выбрать следующее действие."),
    dict(key="study_console", group="auto", type="bool",
         title="Консоль для самообучения",
         about="Хизер может писать расчётные Python-скрипты и проверять примеры или публичные выгрузки "
               "в песочнице. Скрипт может читать публичные JSON и CSV по HTTPS. Ход авторежима виден в чате, "
               "код и источники сохраняются в карточке."),
    dict(key="auto_ask", group="auto", type="bool",
         title="Кнопка «Разрешить» в авторежиме",
         about="Включено — команды с последствиями (что-то поставить, удалить, перезапустить) и "
               "действия мышью и клавиатурой ждут твоей кнопки, как в разговоре. Выключено — в "
               "авторежиме они разрешаются сами, а всё сделанное видно в журнале действий в чате. "
               "Границы в коде остаются прежними: писать она может только в своей папке."),
    dict(key="auto_per_hour", group="auto", type="int", min=1, max=60, step=1, unit="в час",
         title="Не больше шагов в час",
         about="Шаг — одно пробуждение: она делает кусок дела и пишет мини-лог в чат. Предел "
               "достигнут — следующие шаги ждут освобождения места."),
    dict(key="auto_max_steps", group="auto", type="int", min=1, max=200, step=1, unit="за серию",
         title="Не больше шагов до перерыва",
         about="После предела Хизер делает перерыв и продолжает. Авторежим останавливает хозяин."),
    dict(key="auto_pause_minutes", group="auto", type="int", min=0, max=120, step=1, unit="мин",
         title="Пауза после твоего сообщения",
         about="Когда петля уже ходит, твоё сообщение в чат останавливает её на столько минут от "
               "последней реплики: вы можете поговорить. Первое дело она начинает без паузы."),
    dict(key="auto_quiet_from", group="auto", type="time",
         title="Тихие часы: с",
         about="В тихие часы новых шагов нет (журнал и кнопка на месте)."),
    dict(key="auto_quiet_to", group="auto", type="time",
         title="Тихие часы: до",
         about="Одинаковое время «с» и «до» — тихих часов нет."),
    dict(key="homewatch", group="away", type="bool",
         title="Останавливать куб и музыку, когда тебя нет",
         about="Программа сама проверяет камерой, на месте ли ты, останавливает куб и ставит музыку на "
               "паузу, а когда вернёшься — возвращает. Тебе об этом не пишут."),
    dict(key="away_minutes", group="away", type="int", min=2, max=30, step=1, unit="мин",
         title="Через сколько минут без клавиатуры и мыши проверять, ушёл ли ты",
         about="После этого времени программа делает снимок камерой. Человека в кадре нет или темно — "
               "куб и музыка останавливаются. Для неё это же время значит «тебя нет за компьютером»."),
    dict(key="sleep_idle_hours", group="away", type="float", min=1, max=6, step=0.5, unit="ч",
         title="Через сколько часов без тебя она ложится спать",
         about="Во сне она пишет дневник, убирает память и начинает новый день с новой сессией."),
    dict(key="session_soft_tokens", group="memory", type="int", min=100_000, max=500_000,
         step=10_000, unit="токенов",
         title="Размер разговора, после которого она начинает новую сессию",
         about="Каждый ответ перечитывает весь разговор сессии, поэтому большая сессия дорогая. "
               "Выше этого размера при паузе в 10 минут она пишет себе записку и продолжает в новой "
               "сессии. Меньше — дешевле, но чаще «передача дел»."),
    dict(key="session_hard_tokens", group="memory", type="int", min=150_000, max=800_000,
         step=10_000, unit="токенов",
         title="Размер, после которого новая сессия начинается почти сразу",
         about="Выше этого размера хватит паузы в 2 минуты."),
    dict(key="session_idle_hours", group="memory", type="float", min=1, max=12, step=0.5, unit="ч",
         title="Новая сессия после стольких часов молчания",
         about="Если вы не говорили дольше, следующий разговор начнётся в новой сессии."),
    dict(key="media_keep_days", group="memory", type="int", min=7, max=365, step=1, unit="дней",
         title="Сколько дней хранить присланные тобой файлы",
         about="Картинки, видео и документы из чата старше этого срока удаляются."),
    dict(key="home_soft_limit_gb", group="memory", type="int", min=5, max=100, step=1, unit="ГБ",
         title="Предел размера её папки",
         about="Если папка больше, она скажет тебе и посмотрит, что можно убрать."),
    dict(key="voice_volume", group="sound", type="int", min=0, max=100, step=1, unit="%",
         title="Громкость её голоса в колонках",
         about="Тот же ползунок, что в панели плеера. На телефоне голос играет своей громкостью."),
    dict(key="chime_volume", group="sound", type="float", min=0.1, max=1.0, step=0.05, unit="",
         title="Громкость звонка, когда она пишет первой",
         about="От 0,1 (еле слышно) до 1 (в полную силу). Звонок звучит только в режиме «только текст»."),
]

TIME_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


def _coerce(spec: dict, value):
    """Привести значение к типу настройки и зажать в пределы. ValueError — не подходит."""
    t = spec.get("type", "int")
    if t == "bool":
        if isinstance(value, bool):
            return value
        raise ValueError("нужно «да» или «нет»")
    if t == "time":
        m = TIME_RE.match(str(value).strip())
        if not m:
            raise ValueError("время пишется как ЧЧ:ММ")
        return f"{int(m.group(1)):02d}:{m.group(2)}"
    if isinstance(value, bool):
        raise ValueError("нужно число")
    try:
        v = float(value)
    except (TypeError, ValueError):
        raise ValueError("нужно число") from None
    if v != v or v in (float("inf"), float("-inf")):
        raise ValueError("нужно число")
    lo, hi = spec.get("min"), spec.get("max")
    if isinstance(lo, (int, float)):
        v = max(float(lo), v)
    if isinstance(hi, (int, float)):
        v = min(float(hi), v)
    return int(round(v)) if t == "int" else round(v, 3)


def _item(id_: str, spec: dict, value, section: str = "") -> dict:
    out = {"id": id_, "title": str(spec.get("title") or spec.get("key")),
           "about": str(spec.get("about") or ""), "type": spec.get("type", "int"), "value": value,
           "unit": str(spec.get("unit") or ""), "section": section}
    for k in ("min", "max", "step", "default"):
        if spec.get(k) is not None:
            out[k] = spec[k]
    return out


# ------------------------------------------------------------------ модули
def _valid(spec) -> bool:
    # без названия и описания простыми словами настройка в окно не попадает
    return (isinstance(spec, dict) and isinstance(spec.get("key"), str) and spec["key"]
            and bool(spec.get("title")) and bool(spec.get("about"))
            and spec.get("type", "int") in ("int", "float", "bool", "time")
            and isinstance(spec.get("file", "config.json"), str))


def _module_file(mod: dict, spec: dict) -> Path | None:
    """Файл настроек внутри папки модуля (и только внутри неё)."""
    base = Path(mod["path"]).resolve()
    p = (base / str(spec.get("file") or "config.json")).resolve()
    try:
        p.relative_to(base)
    except ValueError:
        return None
    return p if p.suffix == ".json" else None


def _read(path: Path) -> dict:
    try:
        d = json.loads(path.read_text("utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_keys(path: Path, values: dict) -> None:
    data = _read(path)
    data.update(values)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".settings-tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", "utf-8")
    tmp.replace(path)


def module_specs() -> list[tuple[dict, dict]]:
    """(модуль, объявленная им настройка) — по всем включённым модулям."""
    out = []
    for mod in modules.installed():
        if mod.get("error") or not mod.get("enabled"):
            continue
        for spec in mod["manifest"].get("settings") or []:
            if _valid(spec) and _module_file(mod, spec) is not None:
                out.append((mod, spec))
    return out


def reapply(prefs: dict | None = None) -> int:
    """Вернуть в файлы модулей выбор хозяина (после обновления модуля и при запуске)."""
    saved = (prefs or config.load_prefs()).get("module_overrides") or {}
    n = 0
    for mod, spec in module_specs():
        mine = saved.get(mod["name"]) or {}
        if spec["key"] not in mine:
            continue
        path = _module_file(mod, spec)
        try:
            value = _coerce(spec, mine[spec["key"]])
        except ValueError:
            continue
        if path is None or _read(path).get(spec["key"]) == value:
            continue
        try:
            _write_keys(path, {k: value for k in [spec["key"], *(spec.get("also") or [])]})
            n += 1
        except OSError as e:
            log.warning("настройка %s модуля %s не вернулась: %s", spec["key"], mod["name"], e)
    if n:
        log.info("настройки модулей: возвращено значений — %d", n)
    return n


# ------------------------------------------------------------------ снимок и применение
def _today() -> str:
    from datetime import datetime
    return f"{datetime.now():%Y-%m-%d}"


def _virtual_get(core, key: str):
    if key == "followup_mute_today":
        return core.prefs.get("followup_mute_day") == _today()
    if key == "study_enabled":
        return core.study.enabled()
    return None


def snapshot(core) -> dict:
    prefs = core.prefs
    items: dict[str, list] = {g[0]: [] for g in GROUPS}
    for spec in PREFS:
        if spec.get("virtual"):               # не число из prefs, а состояние «на сегодня»
            if spec["key"] == "study_enabled" and (config.DEV or getattr(core, "study", None) is None):
                continue
            items[spec["group"]].append(_item("pref:" + spec["key"], spec,
                                              _virtual_get(core, spec["key"])))
            continue
        value = prefs.get(spec["key"], config.DEFAULT_PREFS.get(spec["key"]))
        items[spec["group"]].append(_item("pref:" + spec["key"],
                                          {**spec, "default": config.DEFAULT_PREFS.get(spec["key"])},
                                          value))
    for mod, spec in module_specs():
        path = _module_file(mod, spec)
        value = _read(path).get(spec["key"], spec.get("default")) if path else spec.get("default")
        items["modules"].append(_item(f"mod:{mod['name']}:{spec['key']}", spec, value,
                                      section=str(mod.get("title") or mod["name"])))
    phone = None
    if core.phone is not None:
        st = core.phone.status()
        online = {c.dev_id for c in core.phone.clients}
        phone = {"net": "everywhere" if st.get("internet") else "home",
                 "tunnel": bool(st.get("tunnel")),
                 "devices": [{"id": d["id"], "name": d.get("name", "?"), "added": d.get("added", ""),
                              "online": d["id"] in online} for d in core.phone.devices.devices]}
    return {"type": "settings",
            "groups": [{"id": g, "title": t, "about": a, "items": items[g]} for g, t, a in GROUPS],
            "phone": phone, "usage": core.usage_text()}


def apply(core, id_: str, value) -> tuple[bool, str]:
    """Применить одну настройку. → (получилось, короткое пояснение для окна)."""
    kind, _, rest = str(id_).partition(":")
    if kind == "pref":
        spec = next((s for s in PREFS if s["key"] == rest), None)
        if spec is None:
            return False, "такой настройки нет"
        try:
            v = _coerce(spec, value)
        except ValueError as e:
            return False, str(e)
        if rest == "voice_volume":
            core.set_voice_volume(v)
        elif rest == "study_enabled":
            if config.DEV or getattr(core, "study", None) is None:
                return False, "самообучение недоступно в этом экземпляре"
            result = core.study.enable() if v else core.study.disable()
            return result["ok"], "сохранено" if result["ok"] else result["result"]
        elif rest == "followup_mute_today":
            core.prefs = config.save_pref("followup_mute_day", _today() if v else "")
        elif rest in ("followup_min_minutes", "followup_max_minutes"):
            # границы не должны перевернуться: вторая подтягивается за первой
            core.prefs = config.save_pref(rest, v)
            lo, hi = core.prefs["followup_min_minutes"], core.prefs["followup_max_minutes"]
            if lo > hi:
                other = "followup_max_minutes" if rest == "followup_min_minutes" else "followup_min_minutes"
                core.prefs = config.save_pref(other, v)
        else:
            core.prefs = config.save_pref(rest, v)
        if rest in ("away_minutes", "sleep_idle_hours") and core.wl is not None:
            core.wl.set_idle_timeouts(core.prefs["away_minutes"], core.prefs["sleep_idle_hours"])
        log.info("настройка %s = %s", rest, v)
        return True, "сохранено"
    if kind == "mod":
        name, _, key = rest.partition(":")
        found = next(((m, s) for m, s in module_specs() if m["name"] == name and s["key"] == key),
                     None)
        if found is None:
            return False, "у модуля нет такой настройки"
        mod, spec = found
        try:
            v = _coerce(spec, value)
        except ValueError as e:
            return False, str(e)
        path = _module_file(mod, spec)
        if path is None:
            return False, "файл настроек модуля не найден"
        try:
            _write_keys(path, {k: v for k in [key, *(spec.get("also") or [])]})
        except OSError as e:
            return False, f"не записалось: {e}"
        saved = dict(core.prefs.get("module_overrides") or {})
        saved[name] = {**(saved.get(name) or {}), key: v}
        core.prefs = config.save_pref("module_overrides", saved)
        # модуль перечитает файл: датчик перезапускается, инструменты — со следующей её реплики
        if mod["manifest"].get("sensor"):
            core.sensors.stop(name)
            core.sensors.sync()
        core.restart_chat = True
        log.info("настройка модуля %s: %s = %s", name, key, v)
        return True, "сохранено, модуль перечитает настройку"
    return False, "такой настройки нет"
