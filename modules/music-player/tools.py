"""Инструменты music-player для Хизер — MCP-сервер по stdio (JSON-RPC 2.0, строка = сообщение).

Вся логика — в player.py. Здесь только список инструментов с описаниями и разбор вызовов.
`python3 tools.py --ui <op>` — команды панели плеера в окне чата (ui.py), без MCP и без Claude.
"""

from __future__ import annotations

import json
import sys

import player

PROTOCOL = "2025-06-18"

_OBJ = {"type": "object", "properties": {}}

TOOLS = [
    {
        "name": "music_play",
        "description": (
            "Включить фоновую музыку. Без query и video_id — «включи музыку»: включает радио и сразу "
            "играет готовую, ещё не звучавшую дорожку (она лежит на диске заранее, старт за "
            "секунду-две) — так и делай, когда хозяин не назвал, что именно поставить. С query: находит дорожку на YouTube по запросу (первая подходящая из трёх, "
            "не длиннее 3 часов и не эфир), скачивает аудио в твою папку tmp/music и играет файл через "
            "mpv без окна. Прежняя музыка выключается — играет всегда одна. Перед запуском проверяет, "
            "что хозяин сам ничего не слушает (браузер, плеер) и что не идёт запись экрана; после "
            "запуска проверяет, что mpv жив и звук правда пошёл. Говори хозяину «играет», только если "
            "инструмент вернул успех. Скачивание может занять до минуты-двух. По умолчанию дорожка "
            "играет по кругу, а при включённом радио (music_autoplay) — один раз; loop=false — один "
            "раз, после неё сама пойдёт очередь или радио. Во время голосового разговора (режимы "
            "«голосовой разговор» и «прогулка», см. music_voice_mode) отказывает без force."),
        "inputSchema": {"type": "object", "properties": {
            "query": {"type": "string", "description": "Что искать: «Boards of Canada Roygbiv», "
                                                       "«Brian Eno Music for Airports». Можно ссылку YouTube."},
            "video_id": {"type": "string", "description": "Необязательно: id ролика YouTube (11 символов) "
                                                          "вместо поиска — точная дорожка."},
            "why": {"type": "string", "description": "Коротко, зачем включаешь (настроение, его просьба) — "
                                                     "попадёт в журнал и в music_status."},
            "loop": {"type": "boolean", "description": "true — по кругу, false — один раз. Не указано — "
                                                       "по кругу, а при включённом радио один раз."},
            "force": {"type": "boolean", "default": False,
                      "description": "true — включить, даже если у хозяина что-то играет. Только когда он "
                                     "сам прямо попросил. Запись экрана force не обходит."},
            "repeat": {"type": "boolean", "default": False,
                       "description": "Правило хозяина: одна и та же дорожка не чаще раза в 72 часа — "
                                      "звучавшую за это время инструмент не включит. true — включить "
                                      "всё равно: только когда хозяин сам попросил именно её."}}},
    },
    {
        "name": "music_pause",
        "description": ("Поставить музыку на паузу (процесс остаётся, позиция сохраняется). Это ручная "
                        "пауза: сама она не снимается, даже если до этого стояла автопауза (music_duck)."),
        "inputSchema": _OBJ,
    },
    {
        "name": "music_resume",
        "description": ("Продолжить музыку с паузы (ручной, автопаузы или паузы на голосовой разговор). Не "
                        "продолжает во время записи экрана, поверх того, что слушает хозяин, и во время "
                        "голосового разговора (кроме force=true по его прямой просьбе; тогда автопаузы не "
                        "будет, пока его звук не стихнет, а паузы на разговор — пока разговор не кончится). "
                        "Автопаузу и паузу на разговор снимать не нужно: они снимаются сами."),
        "inputSchema": {"type": "object", "properties": {"force": {"type": "boolean", "default": False}}},
    },
    {
        "name": "music_stop",
        "description": ("Остановить музыку: плавное затухание и завершение mpv, снимает таймер сна, "
                        "автопереход по очереди и радио (music_autoplay) вместе с его дорожками в "
                        "очереди (то, что ты поставила сама, остаётся). Заодно удаляет из tmp/music "
                        "скачанное старше суток. Выключай перед сном и когда хозяин ушёл, если он не "
                        "просил оставить. Радио после него выключено: при следующем запуске музыки "
                        "включи music_autoplay."),
        "inputSchema": _OBJ,
    },
    {
        "name": "music_volume",
        "description": (f"Громкость музыки 0–100 (выше {player.MAX_VOLUME} не ставится — предел). "
                        f"Сразу меняет то, что играет, и запоминается для следующих запусков. "
                        f"По умолчанию {player.DEFAULT_VOLUME}. Если музыка сейчас приглушена на твой "
                        f"голос, новая громкость тоже приглушена, а когда замолчишь, станет ровно такой."),
        "inputSchema": {"type": "object", "properties": {
            "level": {"type": "integer", "minimum": 0, "maximum": 100}}, "required": ["level"]},
    },
    {
        "name": "music_next",
        "description": ("Включить следующую дорожку из очереди (один проход; после неё очередь пойдёт "
                        "дальше сама). Нескачиваемые дорожки убираются из очереди. Если очередь пуста, а "
                        "радио включено, — сразу подбираю дорожку по правилам радио и включаю её (может "
                        "занять минуту-две); без радио пустая очередь — отказ. Те же проверки, что у "
                        "music_play. Просит совсем другое — reason=variety, временно смени направление "
                        "без дизлайка. Просто переключить без оценки — reason=neutral."),
        "inputSchema": {"type": "object", "properties": {"force": {"type": "boolean", "default": False},
                         "reason": {"type": "string", "enum": ["next", "variety", "neutral"]}}},
    },
    {
        "name": "music_prev",
        "description": ("Вернуться к предыдущей дорожке (помню последние 20). Играет она один раз "
                        "(уже скачанная — сразу, иначе снова качаю по id), а та, что играла, встаёт "
                        "первой в очередь — music_next вернёт к ней. Если ничего не играет — включает "
                        "последнюю игравшую. Это не пропуск: на вкус не влияет. Те же проверки, что у "
                        "music_play (запись экрана, хозяин слушает своё)."),
        "inputSchema": {"type": "object", "properties": {"force": {"type": "boolean", "default": False}}},
    },
    {
        "name": "music_status",
        "description": ("Что сейчас с музыкой: что играет и на какой позиции, на паузе ли (ручная, из-за "
                        "записи экрана, автопауза на его звук или пауза на голосовой разговор — с "
                        "причиной и временем), приглушена ли на твой голос, сколько минут идёт музыка, "
                        "жив ли процесс mpv и есть ли его звук в PipeWire, громкость, таймер сна, "
                        "очередь, автопауза включена ли, режим чата и откуда голос (voice_src: pc или "
                        "phone — только для сведения), последние сбои; при радио — строка «Жилы радио»: чем кончился "
                        "последний подбор (жила, расширение, запасной план, библиотека на диске, «повтор дольше 72 ч: "
                        "подходящих новых нет» или «не нашла») и какие жилы отброшены и почему; строка «В окне недели N "
                        "дорожек, новых кандидатов M» — сколько разных дорожек звучало за 7 суток и сколько "
                        "новых нашёл последний подбор; таймер сна, если стоит (без него по времени музыка не "
                        "останавливается). "
                        "Если файла режима "
                        "чата нет (или он старше суток), первая строка говорит об этом: тогда пауза на "
                        "голосовой разговор работает только через music_voice_mode. Незнакомый режим в "
                        "файле считается обычным (не голосовым). Музыку и очередь не "
                        "меняет, с одним исключением: если играет наш mpv, которого модуль потерял "
                        "(сирота после сбоя запуска или после установки новой версии), подхватывает его "
                        "или останавливает и говорит об этом первой строкой; если он стоял на автопаузе "
                        "или на паузе из-за разговора, пауза такой и остаётся и снимется сама."),
        "inputSchema": _OBJ,
    },
    {
        "name": "music_queue",
        "description": ("Очередь дорожек. action=add — добавить (query или video_id; без них — "
                        "текущую или последнюю игравшую; title — как подписать): встаёт в конец твоих и "
                        "хозяйских, но перед дорожками радио — заказанное играет раньше. action=show — "
                        "показать, action=clear — очистить (запас радио тоже). Добавленное заранее "
                        "скачивается, пока играет предыдущая. Начать очередь, когда ничего не играет, — "
                        "music_next."),
        "inputSchema": {"type": "object", "properties": {
            "action": {"type": "string", "enum": ["add", "show", "clear"]},
            "query": {"type": "string"}, "video_id": {"type": "string"},
            "title": {"type": "string", "description": "Подпись в очереди (необязательно)"},
            "repeat": {"type": "boolean", "default": False,
                       "description": "true — добавить дорожку, звучавшую за последние 72 часа (иначе "
                                      "отказ): только когда хозяин сам попросил именно её."}},
            "required": ["action"]},
    },
    {
        "name": "playlist_save",
        "description": ("Сохранить плейлист под именем: текущая дорожка (если играет) и вся очередь. "
                        "Плейлист с тем же именем перезаписывается."),
        "inputSchema": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]},
    },
    {
        "name": "playlist_play",
        "description": ("Включить плейлист: его дорожки заменяют очередь, первая начинает играть, "
                        "остальные идут по одной. Проверки те же, что у music_play."),
        "inputSchema": {"type": "object", "properties": {
            "name": {"type": "string"}, "force": {"type": "boolean", "default": False}},
            "required": ["name"]},
    },
    {
        "name": "playlist_list",
        "description": "Список плейлистов: имя, сколько дорожек, когда обновлён, первые названия.",
        "inputSchema": _OBJ,
    },
    {
        "name": "playlist_delete",
        "description": "Удалить плейлист по имени.",
        "inputSchema": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]},
    },
    {
        "name": "music_like",
        "description": ("Запомнить, что хозяину понравилась текущая дорожка (или последняя игравшая). "
                        "note — что он сказал или почему (по его словам), tags — жанр и настроение "
                        "(«эмбиент», «ночь», «под работу»). Только по его реакции, не за него. Канал-подборка "
                        "(«Relaxing Game Music», «… OST») исполнителем не становится: лайк остаётся на "
                        "дорожке и метках."),
        "inputSchema": {"type": "object", "properties": {
            "note": {"type": "string"}, "tags": {"type": "array", "items": {"type": "string"}}}},
    },
    {
        "name": "music_dislike",
        "description": ("Отметить текущую или последнюю запись как «не зашла». По умолчанию радио "
                        "исключает запись. scope=artist — исключить всего исполнителя по прямой просьбе. "
                        "Для переключения используй music_next."),
        "inputSchema": {"type": "object", "properties": {
            "note": {"type": "string"}, "tags": {"type": "array", "items": {"type": "string"}},
            "scope": {"type": "string", "enum": ["track", "artist"], "default": "track"}}},
    },
    {
        "name": "music_taste",
        "description": ("Короткая сводка его вкуса: какие исполнители и жанры заходят (по лайкам и "
                        "пометкам), последние лайки с его словами, что не заходит; динамические веса "
                        "исполнителей и меток сейчас (лайк — сильный плюс, «не зашло» — сильный минус, "
                        "дослушал — слабый плюс, пропустил — слабый минус, всё затухает за ~30 дней), "
                        "что заходит ночью, днём и под работу, последние сдвиги весов и доля "
                        "исполнителей за последние 50 дорожек — с предупреждением, если один занял "
                        "больше 30 %; доля повторов за "
                        "неделю — сколько из последних 50 прослушиваний были той же дорожкой, что уже "
                        "звучала за 7 суток до этого. Загляни перед "
                        "тем, как выбрать музыку сама."),
        "inputSchema": _OBJ,
    },
    {
        "name": "music_context",
        "description": (
            "Сообщить, что сейчас происходит, чтобы радио и плейлисты подбирали под это: ты видишь "
            "контекст из разговора и своих знаний, модуль сам переписку и экран не читает. tags — "
            "коротко по-русски: «работа над постом», «тяжёлый день, нужно спокойное», «отдых, кино», "
            "«идём гулять», «перед сном», «настроение светлое». Действует ttl_minutes (по умолчанию "
            "180, от 10 до 720), потом сбрасывается сам; clear=true — снять сразу; без tags — "
            "показать текущий. Ещё контекст пишется к каждому лайку, «не зашло» и дослушиванию: так "
            "модуль учится, что заходит в похожей обстановке. Правила разнообразия контекст не меняет. "
            "Новый или снятый контекст убирает запас радио из очереди — он подбирается заново."),
        "inputSchema": {"type": "object", "properties": {
            "tags": {"type": "array", "items": {"type": "string"},
                     "description": "Метки контекста (до 8, каждая до 40 символов)."},
            "note": {"type": "string", "description": "Необязательно: пояснение своими словами."},
            "ttl_minutes": {"type": "integer", "minimum": 10, "maximum": 720, "default": 180},
            "clear": {"type": "boolean", "default": False, "description": "true — снять контекст."}}},
    },
    {
        "name": "music_build_playlist",
        "description": (
            "Собрать плейлист на заказ по его вкусу: веса лайков и пропусков, контекст (сейчас или "
            "заданный), те же жёсткие правила, что у радио (один исполнитель — не больше 2 подряд и 3 из "
            "12, каждая третья — исследование нового), без «не зашло», без игравшего за неделю (по id "
            "ролика и по названию без пометок вроде Full Album, Official, годов) и без "
            "безликих подборок и уроков (тот же фильтр названий, что у радио). Ищет на "
            "YouTube (до 14 поисков, до 2,5 минут), сохраняет в плейлисты под name (тот же name "
            "перезаписывается) и показывает список. Сам ничего не скачивает и не включает — запуск "
            "через playlist_play. Во время записи экрана не работает."),
        "inputSchema": {"type": "object", "properties": {
            "name": {"type": "string", "description": "Имя плейлиста (до 60 символов)."},
            "count": {"type": "integer", "minimum": 3, "maximum": 40, "default": 15},
            "mood": {"type": "string", "description": "Необязательно: настроение или жанр через запятую "
                                                      "(«спокойное, электроника», «светлое»)."},
            "context": {"type": "string", "description": "Необязательно: для какого контекста — «сейчас» "
                                                         "(по умолчанию), «ночь», «утро», «работа», "
                                                         "«вечер, выходной», «перед сном» и т. п."}},
            "required": ["name"]},
    },
    {
        "name": "music_autoplay",
        "description": (
            "Радио подбирает отдельные треки по вкусу хозяина. В готовой очереди цель — около 35 минут "
            "музыки, ручная очередь играет первой. Кандидаты — из ListenBrainz, поиска по артистам и "
            "меткам, библиотеки и лайков. Проверяю исполнителя и запись, отбрасываю подборки и гайды, "
            "чередую исполнителей. Во всех источниках действует семь суток без повторов. "
            "Если запас иссяк, продолжаю подбор автоматически. Запись экрана, чужой звук и голосовой "
            "разговор учитываются как обычно. on=false убирает радийные записи и отменяет подбор."
        ),
        "inputSchema": {"type": "object", "properties": {
            "on": {"type": "boolean", "description": "true — включить радио, false — выключить."}},
            "required": ["on"]},
    },
    {
        "name": "music_duck",
        "description": (
            "Автопауза, когда у хозяина зазвучало своё (видео или музыка в браузере, мессенджер, звонок, "
            "игра — любой его звук в PipeWire, кроме системных уведомлений и твоего голоса). Пока "
            "играет твоя музыка, модуль раз в полсекунды смотрит потоки PipeWire. Его звук идёт "
            "непрерывно 1,5 с — музыка за 1,5 с затихает и встаёт на паузу (короткие звуки, "
            "звуки уведомлений, не трогают её). Его звук стих на 4 с — музыка сама продолжает, "
            "громкость плавно растёт за 2 с. Твоя или его ручная пауза, стоп или другая дорожка "
            "отменяют автопродолжение. Автопауза дольше 3 часов — музыка останавливается совсем. "
            "Таймер сна идёт и во время автопаузы; радио на автопаузе ничего не "
            "качает. mode=on — включить (так по умолчанию), off — выключить (музыка играет поверх его "
            "звука, как раньше), status — показать настройку, автопаузу сейчас и чей звук идёт, "
            "а ещё все настройки голоса (приглушение на твой голос, пауза на голосовой разговор, "
            "режим чата). Включать музыку поверх его звука по-прежнему нельзя без force. Числа "
            "выше — по умолчанию; действующие показывает status. Голосовые переключатели — "
            "music_duck_voice."),
        "inputSchema": {"type": "object", "properties": {
            "mode": {"type": "string", "enum": ["on", "off", "status"], "default": "status",
                     "description": "on — включить автопаузу, off — выключить, status — показать."}}},
    },
    {
        "name": "music_duck_voice",
        "description": (
            "Музыка и твой голос — два переключателя (по умолчанию оба включены). part=duck — "
            "приглушение: пока ты говоришь вслух (озвучка ответов), музыка за 1 с становится тише "
            "(до 0,3 от выбранной громкости), а через 1,5 с после того, как ты замолчала, за 2 с "
            "возвращается. Это не пауза, сохранённая громкость не меняется; звоночек и голос короче "
            "0,5 с не приглушают. part=talk — пауза на голосовой разговор: в режимах «голосовой "
            "разговор» и «прогулка» музыка за 1,5 с затихает и встаёт на паузу, а когда режим "
            "кончился, за 2 с плавно продолжает (если ты или хозяин не поставили паузу руками). "
            "mode=on/off — включить или выключить выбранное, status — показать все настройки "
            "голоса и режим чата. Пороги и времена правит хозяин в state/config.json."),
        "inputSchema": {"type": "object", "properties": {
            "mode": {"type": "string", "enum": ["on", "off", "status"], "default": "status"},
            "part": {"type": "string", "enum": ["duck", "talk"], "default": "duck",
                     "description": "duck — приглушение на твой голос, talk — пауза на голосовой разговор."}}},
    },
    {
        "name": "music_voice_mode",
        "description": (
            "Режим «голос↔голос» вручную — запасной путь и проверка. Обычно модуль сам узнаёт режим "
            "чата из файла приложения heather/state/mode.json (раз в секунду); пока приложение его "
            "не пишет, music_status первой строкой говорит, что файла нет. mode=on — считать, что "
            "идёт голосовой разговор: музыка за секунду-две плавно встаёт на паузу, music_play без "
            "force отказывает, радио не качает (держится до off, но не дольше суток). mode=off — "
            "снять ручной режим: дальше решает файл, а если в нём не разговор (или файла нет), "
            "музыка, стоявшая на паузе из-за разговора, плавно продолжит. status — показать режим, "
            "его источник (файл или вручную) и настройки. Включай on, когда хозяин сказал, что "
            "начинает голосовой разговор или прогулку, а файла режима нет."),
        "inputSchema": {"type": "object", "properties": {
            "mode": {"type": "string", "enum": ["on", "off", "status"], "default": "status"}}},
    },
    {
        "name": "music_sleep",
        "description": (f"Таймер сна: через minutes минут музыка плавно затихнет и остановится "
                        f"(1–{player.SLEEP_MAX_MIN}; 0 — снять таймер). Работает, даже если разговор "
                        f"закончится. Без таймера музыка по времени не останавливается: играет, пока её "
                        f"не остановят (music_stop)."),
        "inputSchema": {"type": "object", "properties": {
            "minutes": {"type": "integer", "minimum": 0, "maximum": player.SLEEP_MAX_MIN}},
            "required": ["minutes"]},
    },
]

NAMES = {t["name"] for t in TOOLS}


def _text(s: str, error: bool = False) -> dict:
    return {"content": [{"type": "text", "text": s}], "isError": error}


class Server:
    def __init__(self, p: player.Player | None = None):
        self._p = p

    @property
    def p(self) -> player.Player:
        if self._p is None:
            self._p = player.Player()
            try:
                self._p.migrate_state()          # 1.6.4: один раз на живом state/
            except Exception as e:  # noqa: BLE001 — инструменты работают и без миграции
                self._p.log("config", f"миграция: {type(e).__name__}: {e}")
            try:
                if not self._p.alive():
                    self._p.spawn_prepare()      # 1.10.0: тишина и готовых мало — приготовить старт
            except Exception as e:  # noqa: BLE001
                self._p.log("starters", f"пополнение: {type(e).__name__}: {e}")
        return self._p

    def call(self, name, a: dict) -> dict:
        if name not in NAMES:
            return _text(f"нет инструмента {str(name)[:40]}", True)
        p = self.p
        try:
            if name == "music_play":
                loop = a.get("loop")
                ok, text = p.play(a.get("query"), a.get("video_id"), a.get("why"),
                                  None if loop is None else loop is not False, a.get("force") is True,
                                  a.get("repeat") is True)
            elif name == "music_pause":
                ok, text = p.pause()
            elif name == "music_resume":
                ok, text = p.resume(a.get("force") is True)
            elif name == "music_stop":
                ok, text = p.stop()
            elif name == "music_volume":
                ok, text = p.volume(a.get("level"))
            elif name == "music_next":
                reason = a.get("reason", "next")
                if reason not in ("next", "variety", "neutral"):
                    return _text("Непонятная причина переключения.", True)
                opts = {"how": reason} if reason != "next" else {}
                ok, text = p.next(a.get("force") is True, **opts)
            elif name == "music_prev":
                ok, text = p.prev(a.get("force") is True)
            elif name == "music_status":
                ok, text = p.status()
            elif name == "music_queue":
                ok, text = p.queue(a.get("action"), a.get("query"), a.get("video_id"), a.get("title"),
                                   a.get("repeat") is True)
            elif name == "playlist_save":
                ok, text = p.playlist_save(a.get("name"))
            elif name == "playlist_play":
                ok, text = p.playlist_play(a.get("name"), a.get("force") is True)
            elif name == "playlist_list":
                ok, text = p.playlist_list()
            elif name == "playlist_delete":
                ok, text = p.playlist_delete(a.get("name"))
            elif name == "music_like":
                ok, text = p.like(a.get("note"), a.get("tags"))
            elif name == "music_dislike":
                ok, text = p.dislike(a.get("note"), a.get("tags"), a.get("scope", "track"))
            elif name == "music_taste":
                ok, text = p.taste()
            elif name == "music_context":
                ok, text = p.set_context(a.get("tags"), a.get("note"), a.get("ttl_minutes"), a.get("clear"))
            elif name == "music_build_playlist":
                ok, text = p.build_playlist(a.get("name"), a.get("count"), a.get("mood"), a.get("context"))
            elif name == "music_autoplay":
                ok, text = p.autoplay(a.get("on"))
            elif name == "music_duck":
                ok, text = p.duck(a.get("mode"))
            elif name == "music_duck_voice":
                ok, text = p.duck_voice(a.get("mode"), a.get("part"))
            elif name == "music_voice_mode":
                ok, text = p.voice_mode_tool(a.get("mode"))
            else:  # music_sleep
                ok, text = p.sleep(a.get("minutes"))
        except (player.MusicError, player.Busy) as e:
            ok, text = False, str(e)
        except Exception as e:  # noqa: BLE001 — ответ должен уйти, даже если что-то сломалось
            p.log("tool error", f"{name}: {type(e).__name__}: {e}")
            ok, text = False, f"сбой в модуле: {type(e).__name__}: {player.clean(e, 200)}"
        return _text(text, not ok)

    def handle(self, req: dict):
        method = req.get("method")
        params = req.get("params") or {}
        if not isinstance(params, dict):
            params = {}
        if method == "initialize":
            return {"protocolVersion": params.get("protocolVersion") or PROTOCOL,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "music-player", "version": player.VERSION}}
        if method == "tools/list":
            return {"tools": TOOLS}
        if method == "ping":
            return {}
        if method == "tools/call":
            args = params.get("arguments") or {}
            if not isinstance(args, dict):
                args = {}
            return self.call(params.get("name"), args)
        raise KeyError(method)

    def respond(self, line: str) -> str | None:
        """Одна входная строка → одна строка ответа (None для уведомлений и мусора)."""
        line = line.strip()
        if not line:
            return None
        try:
            req = json.loads(line)
        except ValueError:
            return json.dumps({"jsonrpc": "2.0", "id": None,
                               "error": {"code": -32700, "message": "не JSON"}})
        if not isinstance(req, dict) or "id" not in req:
            return None                  # уведомления (notifications/initialized и пр.) — без ответа
        try:
            resp = {"jsonrpc": "2.0", "id": req["id"], "result": self.handle(req)}
        except KeyError:
            resp = {"jsonrpc": "2.0", "id": req["id"],
                    "error": {"code": -32601, "message": f"нет метода {str(req.get('method'))[:60]}"}}
        except Exception as e:  # noqa: BLE001
            resp = {"jsonrpc": "2.0", "id": req["id"],
                    "error": {"code": -32603, "message": player.clean(e, 200)}}
        return json.dumps(resp, ensure_ascii=False)


def main() -> None:
    if sys.argv[1:2] == ["--ui"]:
        import ui                        # панель плеера: одна команда — одна строка JSON
        sys.exit(ui.main(sys.argv[2:]))
    server = Server()
    for line in sys.stdin:
        out = server.respond(line)
        if out is not None:
            sys.stdout.write(out + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
