"""Пути, модели и настройки Хизер.

Два режима запуска:
  обычный          — живая Хизер: state/, память и дневник пишутся, есть день рождения;
  тестовый (--dev) — state-dev/, память и дневник только для чтения (это следит guard.py),
                     дня рождения нет. Так её можно проверять, не «рождая» раньше времени.
"""

from __future__ import annotations

import json
import os
import shutil
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
APP = ROOT / "app"
UI_DIR = ROOT / "ui"
HOME = ROOT / "heather"                              # её дом: рабочая папка всех её сессий
MEMORY = HOME / "memory"
DIARY = HOME / "diary"
RULES = HOME / "rules"
SELF = HOME / "self"
MEDIA = HOME / "media"
MODULES = HOME / "modules"
PERSONA = HOME / "persona.md"
SECRETS = ROOT / "config" / "secrets.env"
GUARD = APP / "heather" / "guard.py"

DEV = os.environ.get("HEATHER_DEV") == "1"
STATE = HOME / ("state-dev" if DEV else "state")
DB = STATE / "heather.db"
PREFS = STATE / "prefs.json"

XDG_RUNTIME = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
RUNTIME = XDG_RUNTIME / ("heather-dev" if DEV else "heather")
CTL_SOCK = RUNTIME / "ctl.sock"
SCREENREC_PID = XDG_RUNTIME / "screenrec.pid"       # пишет ~/bin/screenrec (Super+R)

# Телефон: сертификат, ключ iroh и доверенные устройства (хэши токенов) — только для демона,
# 0700/0600; туннель iroh — бинарь из tunnel/ (cargo build --release, копия в bin/).
PHONE_DIR = ROOT / "config" / "phone"
TUNNEL_BIN = ROOT / "bin" / "heather-tunnel"

# Голосовой разговор: настройки ушей — хозяина (config/). Словарь имён для Whisper — два
# файла: база хозяина (config/) и её дополнения (memory/, ведёт сама, как остальную память).
LISTEN_CONFIG = ROOT / "config" / "listen.json"
VOICE_WORDS_BASE = ROOT / "config" / "voice-words.md"
VOICE_WORDS = MEMORY / "voice-words.md"

# Вход к моделям: всё идёт вызовами `claude -p`. По умолчанию — подписка Anthropic и модели Claude.
# Optional provider settings. Without this file the CLI uses its own login.
BACKEND_FILE = ROOT / "config" / "claude-backend.json"


def load_backend(path: Path = BACKEND_FILE) -> dict:
    """Файл входа → dict; файла нет — {} (подписка Anthropic). Битый файл — ошибка при старте
    демона, а не тихая работа не с тем входом."""
    try:
        text = path.read_text("utf-8")
    except FileNotFoundError:
        return {}
    try:
        data = json.loads(text)
    except (OSError, ValueError) as e:
        raise RuntimeError(f"{path}: не читается ({type(e).__name__})") from None

    def str_map(key: str) -> bool:              # models и env — объекты со строками
        part = data.get(key, {}) if isinstance(data, dict) else None
        return isinstance(part, dict) and all(isinstance(v, str) for v in part.values())

    if not isinstance(data, dict) or not isinstance(data.get("apiKeyHelper", ""), str) \
            or not (str_map("models") and str_map("env")):
        raise RuntimeError(f"{path}: должен быть объект JSON; models и env — объекты со "
                           "строками, apiKeyHelper — строка")
    return data


def backend_settings() -> dict:
    """Часть файла входа для Claude Code (--settings каждого запуска): всё, кроме наших models."""
    return {k: v for k, v in BACKEND.items() if k != "models"}


def models_of(backend: dict) -> dict:
    """Модели по ролям из файла входа; нет файла или роли — модель Claude этой роли.
    Проверка кадра («человек в кадре?», homewatch) без своей роли идёт на модели нервной системы."""
    m = backend.get("models") or {}
    return {"nerves": m.get("nerves", "haiku"),     # сортировка событий, «есть ли повод»
            "frame": m.get("frame") or m.get("nerves", "haiku"),   # кадр камеры, присмотр
            "chat": m.get("chat", "sonnet"),        # разговор, дневник, сон
            "deep": m.get("deep", "opus")}          # «подумай как следует»


BACKEND = load_backend()
_ROLES = models_of(BACKEND)
MODEL_NERVES, MODEL_CHAT, MODEL_DEEP, MODEL_FRAME = (_ROLES[r] for r in ("nerves", "chat", "deep", "frame"))

CLAUDE_BIN = shutil.which("claude") or str(Path.home() / ".local/bin/claude")
CLAUDE_PROXY = os.environ.get("HTTPS_PROXY", "")
ELEVEN_PROXY = os.environ.get("HEATHER_ELEVEN_PROXY", "")

MODULE_TEST_TIMEOUT = 600
# Что видят процессы claude: без секретов демона. Ключ входа к моделям они получают не из
# окружения, а только через помощник ai_key.py (сам Claude Code зовёт его за ключом).
SECRET_ENV_KEYS = {"ELEVENLABS_API_KEY", "ELEVENLABS_VOICE_ID", "ZAI_AUTH_TOKEN", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY"}

MAX_DAILY_CONTACTS = 2

DEFAULT_PREFS = {
    "memory_engine": False,
    "memory_deep": False,
    "memory_rerank": False,
    "memory_graph_search": False,
    "memory_consolidation": False,
    "memory_meta_learning": False,
    "initiative_limit": MAX_DAILY_CONTACTS,  # инициативы и дописки вместе за местный день
    "pulse_minutes": 25,          # как часто нервная система спрашивает себя «есть ли повод»
                                  # (по умолчанию; следующий раз выбирает она сама — в границах ниже)
    "pulse_min_minutes": 10,      # границы выбора интервала — твои, она их не меняет
    "pulse_max_minutes": 90,
    # Сессия разговора: каждая реплика перечитывает её целиком, поэтому она не должна расти
    # без конца. Больше soft и хозяин молчит 10 минут — новая сессия (с запиской-передачей);
    # больше hard — хватит паузы в 2 минуты; молчание от idle_hours часов — тоже новая.
    "session_soft_tokens": 150_000,
    "session_hard_tokens": 250_000,
    "session_idle_hours": 4.0,
    # Дописки также подчиняются более узким ограничениям по времени и реакциям.
    "followup": True,
    "followup_min_minutes": 2,
    "followup_max_minutes": 25,
    "followup_per_hour": 3,
    "followup_per_day": MAX_DAILY_CONTACTS,
    "followup_max_row": 2,        # подряд без его ответа; дальше — тишина до его сообщения
    "followup_quiet_from": "00:30",
    "followup_quiet_to": "09:00",
    "followup_voice": True,       # в голосовом разговоре (вдвое реже и одной фразой)
    "followup_walk": False,       # на прогулке
    "followup_mute_day": "",      # «не писать дописки сегодня»: дата ГГГГ-ММ-ДД
    "homewatch": False,            # останавливать куб и музыку, когда хозяина нет (homewatch.py)
    # Авторежим (autorun.py): она сама ведёт дело по шагам, пока хозяин не остановит. Числа —
    # только его: set_preference их не меняет.
    "auto_ask": True,             # команды с последствиями — через кнопку «Разрешить» (False — в
                                  # авторежиме разрешаются сами и пишутся в журнал действий)
    "auto_per_hour": 12,          # шагов в час
    "study_browser_vision": True,    # Study может посмотреть кадр своей вкладки по необходимости
    "study_console": False,          # Публичные выгрузки через изолированную консоль Study
    "auto_max_steps": 40,         # шагов в серии до перерыва авторежима
    "auto_pause_minutes": 10,     # пауза после его сообщения в чате (когда петля уже ходит)
    "auto_quiet_from": "00:30",   # тихие часы: новых шагов нет
    "auto_quiet_to": "08:00",
    # выбор хозяина в окне настроек для модулей: {модуль: {ключ: значение}} (settings.py)
    "module_overrides": {},
    "away_minutes": 5,            # простой, после которого считается, что тебя нет за компьютером
    "return_note_minutes": 40,    # отсутствие, после которого возвращение — событие
    "sleep_idle_hours": 2.0,      # глубокий простой, после которого она «спит» (дневник)
    "bubble_minutes": 5,          # пузырь без ответа сворачивается в счётчик
    "media_keep_days": 60,        # присланные файлы старше — удаляются (с записью в журнал)
    "home_soft_limit_gb": 10,     # её папка больше — предупреждение ей и тебе
    "chime_volume": 0.45,
    "voice_volume": 100,          # громкость её голоса в колонках, % (ползунок в панели плеера; её
                                  # set_preference не меняет). Телефон играет своей громкостью
    "deep_phrases": [
        "подумай как следует", "подумай хорошенько", "хорошенько подумай", "подумай глубоко",
        "подумай серьёзно", "подумай серьезно", "включи все мозги", "подумай очень внимательно",
        "глубоко подумай", "как следует подумай",
    ],
}
# Что она может поменять сама (инструмент set_preference) и в каких пределах.
PREF_LIMITS = {
    "pulse_minutes": (10, 90),          # не шире твоих границ pulse_min/max_minutes
    "return_note_minutes": (15, 240),
    "chime_volume": (0.1, 1.0),
}

_prefs_lock = threading.Lock()


def daily_limit(value) -> int:
    """Старые настройки могли разрешать десятки сообщений в день."""
    try:
        return max(1, min(int(value), MAX_DAILY_CONTACTS))
    except (TypeError, ValueError, OverflowError):
        return MAX_DAILY_CONTACTS


def load_prefs() -> dict:
    with _prefs_lock:
        data = {}
        try:
            data = json.loads(PREFS.read_text("utf-8"))
        except (OSError, ValueError):
            pass
        merged = dict(DEFAULT_PREFS)
        merged.update({k: v for k, v in data.items() if k in DEFAULT_PREFS})
        for key in ("initiative_limit", "followup_per_day"):
            merged[key] = daily_limit(merged[key])
        return merged


def save_pref(key: str, value) -> dict:
    with _prefs_lock:
        data = {}
        try:
            data = json.loads(PREFS.read_text("utf-8"))
        except (OSError, ValueError):
            pass
        data[key] = value
        PREFS.parent.mkdir(parents=True, exist_ok=True)
        tmp = PREFS.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), "utf-8")
        tmp.replace(PREFS)
    return load_prefs()


def load_secrets() -> dict:
    """config/secrets.env (KEY=VALUE). Читает только демон; процессам claude не передаётся."""
    out = {}
    try:
        for line in SECRETS.read_text("utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return out


def claude_env() -> dict:
    """Окружение для процессов claude: прокси, PATH с ~/.local/bin, без секретов демона."""
    env = {k: v for k, v in os.environ.items() if k not in SECRET_ENV_KEYS}
    if CLAUDE_PROXY:
        env["HTTPS_PROXY"] = CLAUDE_PROXY
    env.setdefault("NO_PROXY", "localhost,127.0.0.1")
    path = env.get("PATH", "/usr/bin:/bin")
    local_bin = str(Path.home() / ".local/bin")
    if local_bin not in path.split(":"):
        env["PATH"] = f"{local_bin}:{path}"
    env["HEATHER_SOCKET"] = str(CTL_SOCK)
    if DEV:
        env["HEATHER_DEV"] = "1"
    return env


def ensure_dirs() -> None:
    for d in (STATE, MEDIA, MODULES, DIARY, MEMORY, RUNTIME):
        d.mkdir(parents=True, exist_ok=True)
    os.chmod(RUNTIME, 0o700)
