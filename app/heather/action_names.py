"""Короткие названия для журнала. Достаточно имени вызова, без параметров и содержимого ответа."""

BUILTINS = {
    "Read": "Чтение файла", "Write": "Запись файла", "Edit": "Изменение файла",
    "MultiEdit": "Правки в файле", "NotebookEdit": "Изменение блокнота",
    "Bash": "Выполнение команды", "Glob": "Поиск файлов", "Grep": "Поиск по содержимому файлов",
    "WebSearch": "Поиск в интернете", "WebFetch": "Чтение веб-страницы",
    "Agent": "Запуск подзадачи", "Task": "Запуск подзадачи", "ToolSearch": "Поиск инструмента",
    "TodoWrite": "Обновление списка дел", "TaskCreate": "Создание задачи",
    "TaskList": "Просмотр задач", "TaskUpdate": "Обновление задачи", "TaskGet": "Чтение задачи",
    "TaskOutput": "Получение результата задачи", "TaskStop": "Остановка задачи",
    "Skill": "Применение навыка", "AskUserQuestion": "Уточнение у владельца",
}
CORE = {
    "finish_wake": "Итог фоновой проверки",
    "moment": "Проверка текущей обстановки",
    "permission": "Запрос разрешения", "private_material": "Обращение к хранилищу ключей",
    "dependency_audit": "Проверка зависимости", "calculate_in_sandbox": "Расчёт в песочнице",
    "firefox": "Работа в Firefox", "send_file": "Прикрепление файла", "recall": "Поиск в памяти",
    "check_public_dataset": "Проверка открытых данных", "report_study_use": "Оценка пользы урока",
    "remember_behavior": "Сохранение правила поведения", "suspend_after_reply": "Запрос сна после ответа",
    "set_preference": "Изменение настройки", "list_modules": "Просмотр списка модулей",
    "set_module_enabled": "Переключение модуля",
}
MODULES = {
    "ad_calendar": {
        "ad_add": "Добавление рекламы в календарь", "calendar_list": "Просмотр календаря",
        "calendar_free": "Поиск свободных дат", "ad_note": "Заметка к рекламе",
        "ad_update": "Изменение записи о рекламе", "ad_cancel": "Отмена рекламы",
        "ad_paid": "Отметка об оплате рекламы", "calendar_check": "Проверка календаря",
        "ledger_summary": "Сводка по оплатам", "ad_agenda": "План размещений",
    },
    "deep_research": {
        "research_start": "Запуск исследования", "research_status": "Проверка хода исследования",
        "research_result": "Получение результатов исследования", "research_list": "Просмотр исследований",
        "research_cancel": "Отмена исследования",
    },
    "ears": {
        "listen_system": "Распознавание звука компьютера", "listen_mic": "Распознавание с микрофона",
        "now_playing": "Проверка текущего трека", "ears_status": "Проверка доступности звука",
    },
    "gearcube_guard": {
        "gearcube_status": "Проверка состояния куба", "gearcube_stop": "Остановка куба",
        "gearcube_start": "Запуск куба", "gearcube_rpm": "Настройка оборотов куба",
        "gearcube_pwr": "Настройка мощности куба", "gearcube_dir": "Смена направления вращения куба",
        "gearcube_set": "Настройка куба",
    },
    "hands": {
        "hands_status": "Проверка управления окнами", "hands_launch": "Запуск приложения",
        "hands_windows": "Просмотр открытых окон", "hands_look": "Просмотр окна",
        "hands_find": "Поиск элемента на экране", "hands_click": "Щелчок мышью",
        "hands_type": "Ввод текста", "hands_key": "Нажатие клавиши", "hands_scroll": "Прокрутка",
        "hands_drag": "Перетаскивание", "hands_close": "Закрытие окна", "hands_forget": "Очистка данных окна",
    },
    "heather_timers": {
        "set_timer": "Установка таймера", "list_timers": "Просмотр таймеров", "cancel_timer": "Отмена таймера",
    },
    "image_gen": {
        "generate_image": "Создание изображения", "generate_images": "Создание серии изображений",
        "image_gen_models": "Список моделей для рисования", "image_gen_status": "Проверка готовности изображения",
    },
    "moex_data": {
        "moex_quote": "Проверка котировки", "moex_candles": "Получение истории торгов",
        "moex_dividends": "Проверка дивидендов", "moex_index": "Проверка биржевого индекса",
        "moex_watchlist": "Просмотр списка бумаг", "moex_status": "Проверка связи с биржей",
    },
    "music_player": {
        "music_play": "Включение музыки", "music_resume": "Возобновление музыки",
        "playlist_play": "Запуск плейлиста", "music_pause": "Пауза в музыке", "music_stop": "Остановка музыки",
        "music_volume": "Изменение громкости", "music_next": "Переход к следующему треку",
        "music_prev": "Возврат к предыдущему треку", "music_status": "Проверка плеера",
        "music_queue": "Работа с очередью музыки", "playlist_save": "Сохранение плейлиста",
        "playlist_list": "Просмотр плейлистов", "playlist_delete": "Удаление плейлиста",
        "music_like": "Отметка «Нравится»", "music_dislike": "Отметка «Не нравится»",
        "music_taste": "Просмотр музыкальных предпочтений", "music_context": "Проверка истории музыки",
        "music_build_playlist": "Подбор треков", "music_autoplay": "Настройка радио",
        "music_duck": "Приглушение музыки", "music_duck_voice": "Приглушение музыки на время речи",
        "music_voice_mode": "Настройка музыки при разговоре", "music_sleep": "Таймер отключения музыки",
    },
    "point_overlay": {"snapshot": "Снимок экрана для указки", "point": "Указание на экране",
                      "clear": "Скрытие указки"},
    "presence_snapshot": {"presence_snapshot": "Снимок обстановки", "presence_clear": "Удаление снимка",
                          "presence_status": "Проверка доступности снимка"},
    "wallpaper_keeper": {
        "wallpaper_set": "Смена обоев", "wallpaper_status": "Проверка текущих обоев",
        "wallpaper_revert": "Возврат прежних обоев", "wallpaper_list": "Просмотр обоев",
        "wallpaper_rate": "Оценка обоев",
    },
    "work_watch": {"summary": "Сводка активности", "recent_days": "Активность за последние дни",
                   "screen_text": "Чтение текста с экрана"},
}


def label(tool, titles):
    if tool.startswith("mcp__mod_"):
        module, _, operation = tool.removeprefix("mcp__mod_").partition("__")
        return MODULES.get(module, {}).get(operation) or " · ".join(
            part for part in (titles.get(module, module), operation) if part)
    if tool.startswith("mcp__heather__"):
        name = tool.removeprefix("mcp__heather__")
        return CORE.get(name, "Хизер · " + name)
    return BUILTINS.get(tool, tool)
