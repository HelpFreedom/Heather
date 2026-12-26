"""Проигрыватель с очередью, плейлистами, радио и локальным управлением mpv."""

from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
import re
import secrets
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
from collections import Counter
from pathlib import Path

MODULE_DIR = Path(__file__).resolve().parent
if str(MODULE_DIR) not in sys.path:      # сторож запускается с -I: папки скрипта в sys.path нет
    sys.path.insert(0, str(MODULE_DIR))

import audio_levels  # noqa: E402
import desk  # noqa: E402
import prefs  # noqa: E402
import radio  # noqa: E402
import recommendations  # noqa: E402

VERSION = "1.11.0"
HEATHER_HOME = MODULE_DIR.parent.parent        # heather/modules/<модуль>
CATALOG_ADVISOR = HEATHER_HOME.parent / "app" / "heather" / "catalog_match.py"
STATE_DIR = MODULE_DIR / "state"
MUSIC_DIR = HEATHER_HOME / "tmp" / "music"

CLIENT = "heather-music"          # имя потока в PipeWire и заголовок mpv — так узнаём свой звук
DEFAULT_VOLUME = 45
MAX_VOLUME = 80
KEEP_SECONDS = 24 * 3600          # недокачанные обрывки старше суток удаляются
# 1.9.0: бережный YouTube, библиотека на диске, SoundCloud
YT_MIN_GAP = 4.0                  # между обращениями к YouTube — не чаще
YT_BLOCK_STEPS = (5 * 60, 15 * 60, 30 * 60, 3600)   # 1.10.0: перерыв после «вы не бот?» на обоих путях
PROXY_ENV = ("http_proxy", "https_proxy", "all_proxy")   # без них — второй путь к YouTube (напрямую)
SC_ID_RE = re.compile(r"^sc-[A-Za-z0-9_-]{1,60}$")       # 1.10.0: номер дорожки, взятой с SoundCloud
SC_DIRECT_TIMEOUT = 60.0          # SoundCloud напрямую: дольше не ждём, идём через прокси
SC_WORDS_SHARE = 0.7              # столько значимых слов искомого должно быть в найденном
SC_DURATION_TOL = 0.15            # и длина — в пределах 15 % (но не строже 20 с)
SC_ALBUM_MIN = 15 * 60            # искали альбом — найденное не короче
MANUAL_REPEAT_SECONDS = 72 * 3600  # 1.10.0: заказ Хизер той же дорожки — не чаще (без repeat=true)
BOT_RE = re.compile(r"Sign in to confirm|not a bot|HTTP Error 429|Too Many Requests", re.I)
LIBRARY_MAX_GB = 6.0              # предел папки tmp/music (library_max_gb в config.json)
LIBRARY_LIMITS = (1.0, 100.0)
PARTIAL_SUFFIXES = (".part", ".ytdl", ".tmp")
SC_MIN_SECONDS = 90               # короче — на SoundCloud это обычно 30-секундный отрывок
LIBRARY_VEIN = "library"
CLEANUP_EVERY = 3600              # 1.8.0: и раз в час, пока работает сторож (радио идёт сутками)
MAX_TRACK_SECONDS = 3 * 3600      # длиннее трёх часов и прямые эфиры не качаем
MAX_FILESIZE = "400M"
DOWNLOAD_TIMEOUT = 180.0
STARTERS_MIN = 2                  # 1.10.0: столько готовых дорожек держим для старта из тишины
STARTERS_MAX = 16
RADIO_READY_RESERVE = 12
RADIO_QUEUE_BEFORE_RESERVE = 8
RADIO_QUEUE_LOW_WATER = 4
RADIO_RESERVE_PER_ARTIST = 2
RADIO_LOW_RETRY = 10.0
RADIO_EXPLORE_GAP = 4
RADIO_COURAGE_GAP = 30
RADIO_COURAGE_INTERVAL = 2 * 3600
RADIO_COURAGE_READY = 6
RADIO_COURAGE_TAGS = (("bossa nova",), ("dub",), ("bluegrass",), ("soul",), ("world music",))
RADIO_ARTIST_SEARCH_RESULTS = 30
RADIO_SC_PROBE_TIMEOUT = 25.0
RADIO_EMPTY_RESERVE = "Готовый запас пуст. Радио пополняет его в фоне."
RADIO_RESERVE_ERROR = f"Следующая: {RADIO_EMPTY_RESERVE}"
PREPARE_TRIES = 4                 # подборов на одно пополнение стартового запаса
QUICK_DOWNLOAD_TIMEOUT = 60.0     # 1.10.0: играть нечего — на одну загрузку не дольше, потом следующая
THROTTLED_RATE = "100K"           # медленнее — yt-dlp считает, что YouTube душит, и берёт ссылку заново
SLEEP_MAX_MIN = 600
QUEUE_MAX = 100
PLAYLISTS_MAX = 50
PLAYLIST_ENTRIES_MAX = 200
TASTE_MAX = 500
VERIFY_SECONDS = 18.0             # 1.5.1: двухчасовой файл mpv открывает дольше 8 с
VERIFY_POLL = 0.25
LOCK_TIMEOUT = 25.0               # дольше проверки запуска: вызов во время неё ждёт, а не падает
WATCH_TICK = 3.0
RECORDING_WAIT_MAX = 3 * 3600     # очередь ждёт конца записи экрана не дольше
PREFETCH_RETRY = 300.0
LOG_MAX = 256 * 1024
RECORDERS = {"wf-recorder", "wl-screenrec", "gpu-screen-recorder"}
AUTO_CANCELLED = "Автопереход отменён: музыку остановили или очередь изменилась."
FILE_GONE = "Файл дорожки пропал, пока я её включала, — не переключаю. Попробуй ещё раз."
HISTORY_MAX = 500                 # 1.6.5: записей старше HISTORY_KEEP — не больше стольких всего
HISTORY_KEEP = 14 * 24 * 3600     # 1.6.5: всё за 14 дней хранится без обрезки по числу
HISTORY_HARD_MAX = 20000          # только защита от порчи: 14 дней по 2 минуты — около 10 000
PLAYS_KEEP = HISTORY_KEEP         # 1.6.5: журнал вне state/ (plays.json) — тоже 14 дней (было двое суток)
PLAYS_MIRROR_MAX = HISTORY_HARD_MAX
MODE_WARNED_MAX = 50              # 1.6.1: столько незнакомых режимов помним (предупреждение — один раз)
RADIO_BUFFER = 2                  # 1.4.0: запас радио — в очереди не меньше двух дорожек
RADIO_BUFFER_SECONDS = 35 * 60
RADIO_BUFFER_MAX = 18
RADIO_RETRY = 30.0                # после неудачного подбора — не чаще раза в 30 с
RADIO_RETRY_LONG = 600.0          # а после RADIO_FAIL_MAX сбоев подряд (пока играет) — раз в 10 мин
RADIO_TRIAL_RETRY_LONG = 60.0     # у поставщиков пробного подбора есть собственная задержка повторов
RADIO_PICK_WAIT = 8.0             # ⏭ ждёт текущий фоновый подбор, если готовая очередь пуста
RADIO_FAIL_MAX = 3                # после стольких сбоев реже повторяем подбор
RADIO_ATTEMPTS = 3                # загрузок на один подбор (403, пусто — следующий кандидат)
RADIO_SEARCHES = 4                # поисков на один подбор (music_build_playlist)
CATALOG_TAGS = (("instrumental", "downtempo"), ("ambient", "instrumental"),
                ("electronic", "instrumental"))
CATALOG_TTL = 12 * 3600
CATALOG_RETRY = 15 * 60
CATALOG_TRIAL_LOOKUPS = 6
SIMILARITY_SEEDS = 8
SIMILARITY_TTL = 24 * 3600
UNAVAILABLE_TTL = 2 * 3600
UNAVAILABLE_VIDEO = re.compile(r"video (?:is (?:not available|unavailable|private)|unavailable|has been removed)"
                               r"|private video|removed by the uploader", re.I)
RECOMMENDATION_FIELDS = ("feature_tags", "catalog_pool", "seed_artist")
CATALOG_MEDIA_FIELDS = ("media_credit", "media_track")
CATALOG_ADVICE_INTERVAL = 120
RECORDING_FIELDS = ("recording_mbid", "source_id", "audio_key", "catalog_id")
QUEUE_PROMOTION = 1.0             # небольшая разница вкуса не меняет порядок готового запаса
FALLBACK_ATTEMPTS = 2             # 1.6.3: загрузок запасного плана (лайки хозяина) на один подбор
VEIN_LOG_REPEAT = 3600.0          # 1.6.3: одна и та же строка о жиле в log.txt — не чаще раза в час
VEINS_MAX = 300                   # 1.6.3: закрытых жил в radio_veins.json не больше
DISLIKE_KEY = "radio_dislike_artist"   # 1.6.3: «не зашло» на исполнителя: "24h" или "forever"
DISLIKE_DEFAULT = "forever"
COMPILATION_KEY = "radio_compilation_channels"   # 1.7.0: каналы-подборки, помеченные хозяином
MIGRATION_KEY = "radio_migration_version"   # 1.6.4: до какой версии миграция состояния сделана
MIGRATION_VERSION = 5
# (1.7.0: сами правила — в radio.py, ими пользуется и проверка «не зашло»)
DISLIKE_HOURS_LIMITS = (1, 24 * 30)
SEARCH_RESULTS = 10
SEARCH_TIMEOUT = 60.0
RADIO_JOB = {"radio_job": True, "title": "подбор для радио"}   # работа сторожу вместо записи очереди
RADIO_EMPTY_EVERY = 3 * 3600      # не чаще раза в 3 часа для события radio_empty
CONTEXT_TTL_DEFAULT = 180         # минут: контекст от Хизер живёт 3 часа
CONTEXT_TTL_MAX = 720
CONTEXT_TAGS_MAX = 8
FINISH_SLACK = 15.0               # «дослушана»: остановилась не дальше 15 с от конца
PL_DEFAULT = 15
PL_MAX = 40
PL_SEARCHES = 14                  # поисков на один плейлист (каждый — один yt-dlp)
PL_SECONDS = 150.0                # и не дольше 2,5 минут
BACK_MAX = 20                     # «назад» (music_prev): столько прежних дорожек помним
PUBLISH_EVERY = 1.0               # now.json обновляется раз в секунду, пока что-то играет

# 1.5.0: автопауза на чужой звук. Значения по умолчанию; файл настроек state/config.json может их
# поменять в пределах DUCK_LIMITS (там же ключ duck — включена ли автопауза, его ставит music_duck).
DUCK_DEFAULTS = {
    "duck": True,               # ставить ли музыку на паузу, когда у хозяина зазвучало своё
    "duck_threshold_s": 1.5,    # чужой поток должен звучать непрерывно столько (уведомления короче)
    "duck_resume_s": 4.0,       # продолжить, когда чужого звука нет непрерывно столько
    "duck_fade_out_s": 1.5,     # затухание перед автопаузой
    "duck_fade_in_s": 2.0,      # нарастание от 0 до заданной громкости при продолжении
    "duck_max_pause_h": 3.0,    # автопауза дольше — музыка останавливается совсем
    "duck_poll_s": 0.5,         # как часто сторож смотрит потоки PipeWire
}
DUCK_LIMITS = {"duck_threshold_s": (0.5, 30.0), "duck_resume_s": (1.0, 120.0),
               "duck_fade_out_s": (0.0, 5.0), "duck_fade_in_s": (0.0, 10.0),
               "duck_max_pause_h": (0.25, 12.0), "duck_poll_s": (0.5, 1.0)}
DUCK_IGNORED_ROLES = ("event", "notification")    # системные звуки — не «хозяин слушает»
# 1.5.1: фильтр названий радио и плейлистов в state/config.json. Нет ключа — модуль один раз
# дописывает в файл значения по умолчанию (остальные ключи не трогает), чтобы хозяину было что
# править. Пустой список — фильтр выключен.
TITLE_KEY = "radio_title_block"
TITLE_VER_KEY = "radio_title_block_version"   # 1.6.2: версия списка, до которой дописаны новые правила
FILTER_LOG_REPEAT = 24 * 3600     # 1.6.2: один и тот же отброшенный — в журнал не чаще раза в сутки
FILTER_LOG_MAX = 500
EXPLORE_MAX_KEY = "radio_explore_max_minutes"
EXPLORE_MAX_DEFAULT = 100
EXPLORE_MAX_LIMITS = (20, 180)
FADE_STEP = 0.1                   # шаг затухания и нарастания громкости, с

# 1.6.0: голос Хизер. Названия затуханий — по направлению громкости музыки, как у автопаузы:
# *_fade_out_s — музыка становится тише, *_fade_in_s — громче. (В задании пара приглушения
# названа «voice_duck_fade_in/out = 1 и 2 с»: 1 с — приглушение входит, 2 с — уходит.)
VOICE_DEFAULTS = {
    "voice_duck": True,             # приглушать музыку, пока Хизер говорит вслух
    "voice_duck_level": 0.3,        # до какой доли выбранной громкости
    "voice_duck_fade_out_s": 1.0,   # музыка тише за 1 с
    "voice_duck_fade_in_s": 2.0,    # и громче за 2 с, когда голос стих
    "voice_duck_hold_s": 1.5,       # голос стих непрерывно столько — возвращаем громкость
    "voice_duck_threshold_s": 0.5,  # голос звучит непрерывно столько — приглушаем
    "talk_pause": True,             # пауза на время режима «голос↔голос» (talk, walk)
    "talk_pause_fade_out_s": 1.5,   # затухание перед паузой
    "talk_pause_fade_in_s": 2.0,    # нарастание после
}
VOICE_LIMITS = {"voice_duck_level": (0.0, 1.0), "voice_duck_fade_out_s": (0.0, 5.0),
                "voice_duck_fade_in_s": (0.0, 10.0), "voice_duck_hold_s": (0.5, 30.0),
                "voice_duck_threshold_s": (0.0, 10.0), "talk_pause_fade_out_s": (0.0, 5.0),
                "talk_pause_fade_in_s": (0.0, 10.0)}
VOICE_ARG = "--title=heather-voice"   # так приложение запускает mpv озвучки (app/heather/speech.py)
MODE_FILE = HEATHER_HOME / "state" / "mode.json"   # режим чата: пишет приложение, модуль только читает
MODE_STALE = 24 * 3600            # файл режима и ручной флаг старше суток — режим «неизвестно»
MODE_EVERY = 1.0                  # сторож читает файл режима не чаще раза в секунду
MODE_MAX_BYTES = 64 * 1024
# app/heather/brain.py зовёт голосовые режимы voice и walk; в файле по заданию — talk и walk
TALK_MODES = {"talk": "голосовой разговор", "voice": "голосовой разговор", "walk": "прогулка"}
QUIET_MODES = {"text": "только текст", "voice_text": "голос и текст", "both": "голос и текст",
               "silent": "тишина", "silence": "тишина"}

ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
YT_URL_RE = re.compile(
    r"^\s*(?:https?://)?(?:www\.|m\.|music\.)?"
    r"(?:youtube\.com/(?:watch\?(?:[^#\s]*&)?v=|shorts/|live/)|youtu\.be/)([A-Za-z0-9_-]{11})(?![A-Za-z0-9_-])")
URL_RE = re.compile(r"(?:[a-z][a-z0-9+.-]*://|www\.)\S+", re.I)
CTRL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f  ]")
SECRET_ENV = ("KEY", "TOKEN", "SECRET", "PASSWORD", "PASSWD", "COOKIE", "CREDENTIAL", "AUTH")

SEED_TASTE = {
    "likes": [{"title": "Roygbiv", "artist": "Boards of Canada", "id": None,
               "query": "Boards of Canada Roygbiv", "note": "эта мне понравилась",
               "tags": ["эмбиент"], "date": "2026-11-15"}],
    "dislikes": [{"title": "Floating Into the Night", "artist": "Angelo Badalamenti", "id": None,
                  "query": "Angelo Badalamenti Floating Into the Night", "note": "не зашло",
                  "tags": [], "date": "2026-11-15"}],
}


class MusicError(Exception):
    """Понятная причина отказа — уходит Хизер как есть."""


class Busy(Exception):
    """Замок состояния занят слишком долго."""


# ====================================================================== мелочи
def clean(text, limit: int = 200) -> str:
    """Строка для показа и журнала: без управляющих символов и без ссылок."""
    s = CTRL_RE.sub(" ", str(text if text is not None else ""))
    s = URL_RE.sub("<ссылка>", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s[:limit]


def fmt_dur(sec) -> str:
    try:
        sec = int(float(sec))
    except (TypeError, ValueError):
        return "?"
    if sec < 0:
        return "?"
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def hhmm(t: float) -> str:
    return time.strftime("%H:%M", time.localtime(t))


def plural(n: int, one: str, few: str, many: str) -> str:
    """1.6.5: «1 дорожка», «2 дорожки», «5 дорожек»."""
    n = abs(int(n))
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


def fmt_ago(sec) -> str:
    """1.6.5: «3 сут 4 ч», «50 ч», «20 мин» — сколько прошло (для повтора в статусе)."""
    try:
        sec = max(0, int(float(sec)))
    except (TypeError, ValueError):
        return "?"
    d, rem = divmod(sec, 86400)
    h = rem // 3600
    if d >= 2:
        return f"{d} сут" + (f" {h} ч" if h else "")
    if sec >= 3600:
        return f"{sec // 3600} ч"
    return f"{max(1, sec // 60)} мин"


def ru_date(iso: str) -> str:
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", str(iso or ""))
    return f"{m.group(3)}.{m.group(2)}.{m.group(1)}" if m else "?"


def read_json(path: Path) -> dict | None:
    """None — файла нет или он испорчен (испорченный откладывается в .broken)."""
    try:
        data = json.loads(path.read_text("utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        try:
            os.replace(path, path.with_name(path.name + ".broken"))
        except OSError:
            pass
        return None
    return data if isinstance(data, dict) else None


def write_json(path: Path, data: dict) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


class FileLock:
    """flock на файле; одна блокировка на открытие, поэтому работает и между потоками."""

    def __init__(self, path: Path, timeout: float):
        self.path, self.timeout, self.fd = path, timeout, -1

    def __enter__(self):
        self.fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    os.close(self.fd)
                    raise Busy("состояние плеера занято другим вызовом, попробуй ещё раз") from None
                time.sleep(0.05)

    def __exit__(self, *exc):
        try:
            fcntl.flock(self.fd, fcntl.LOCK_UN)
        finally:
            os.close(self.fd)


# ====================================================================== система
def screen_recording(runtime_dir: str | None = None, proc: str = "/proc") -> bool:
    """Как у других модулей: pid-файл Super+R ($XDG_RUNTIME_DIR/screenrec.pid) или процесс
    wf-recorder / wl-screenrec / gpu-screen-recorder."""
    runtime_dir = runtime_dir or os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    try:
        pid = Path(runtime_dir, "screenrec.pid").read_text().split()[0]
        if pid.isdigit() and Path(proc, pid, "comm").read_text().strip() in RECORDERS:
            return True
    except (OSError, IndexError):
        pass
    try:
        entries = os.listdir(proc)
    except OSError:
        return False
    for e in entries:
        if e.isdigit():
            try:
                if Path(proc, e, "comm").read_text().strip() in RECORDERS:
                    return True
            except OSError:
                continue
    return False


def safe_env() -> dict:
    """Окружение для yt-dlp и mpv: без переменных, похожих на секреты (прокси остаются)."""
    return {k: v for k, v in os.environ.items() if not any(b in k.upper() for b in SECRET_ENV)}


def advise_catalog_match(request: dict) -> int | None:
    if not CATALOG_ADVISOR.is_file():
        return None
    try:
        p = subprocess.run([sys.executable, "-I", "-B", str(CATALOG_ADVISOR)],
                           input=json.dumps(request, ensure_ascii=False), capture_output=True,
                           encoding="utf-8", timeout=23, env=safe_env())
        return json.loads(p.stdout) if p.returncode == 0 else None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


class Host:
    """Внешние программы. В тестах PATH указывает на заглушки."""

    def run(self, cmd: list[str], timeout: float = 10.0, cwd: str | None = None,
            direct: bool = False) -> tuple[int, str, str]:
        """direct — без прокси (1.10.0: второй путь к YouTube)."""
        env = safe_env()
        if direct:
            env = {k: v for k, v in env.items() if k.lower() not in PROXY_ENV}
        try:
            p = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                               errors="replace", timeout=timeout, env=env, cwd=cwd)
        except subprocess.TimeoutExpired:
            return 124, "", "timeout"
        except OSError as e:
            return 127, "", f"не запустилась {cmd[0]}: {e.strerror or e}"
        return p.returncode, p.stdout, p.stderr

    def spawn(self, cmd: list[str], log_path: Path | None = None, cwd: str | None = None) -> int:
        """Отдельная сессия (не умирает вместе с вызвавшим); поток-сборщик забирает завершившийся
        процесс, пока мы живы, а после нас его подберёт systemd."""
        logf = open(log_path, "wb") if log_path else None   # noqa: SIM115
        try:
            p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=logf or subprocess.DEVNULL, start_new_session=True,
                                 close_fds=True, env=safe_env(), cwd=cwd)
        finally:
            if logf:
                logf.close()
        threading.Thread(target=p.wait, daemon=True).start()
        return p.pid


def proc_state(pid: int) -> str:
    try:
        s = Path(f"/proc/{pid}/stat").read_text()
        return s[s.rindex(")") + 2:].split()[0]
    except (OSError, ValueError, IndexError):
        return ""


def pid_alive(pid) -> bool:
    """Процесс есть и не зомби."""
    return isinstance(pid, int) and not isinstance(pid, bool) and pid > 0 and \
        proc_state(pid) not in ("", "Z", "X", "x")


def proc_cmdline(pid: int) -> list[bytes]:
    try:
        return Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
    except OSError:
        return []


def proc_session(pid: int) -> int | None:
    """Номер сессии процесса (поле session в /proc/<pid>/stat)."""
    try:
        s = Path(f"/proc/{pid}/stat").read_text()
        return int(s[s.rindex(")") + 2:].split()[3])
    except (OSError, ValueError, IndexError):
        return None


def mpv_pids(*socks: Path) -> list[int]:
    """Живые процессы, запущенные с одним из наших IPC-сокетов. Зомби не считаются."""
    needles = {f"--input-ipc-server={s}".encode() for s in socks}
    out = []
    me = os.getpid()
    try:
        entries = os.listdir("/proc")
    except OSError:
        return out
    for e in entries:
        if not e.isdigit() or int(e) == me:
            continue
        try:
            cmd = Path("/proc", e, "cmdline").read_bytes()
        except OSError:
            continue
        if needles.intersection(cmd.split(b"\0")) and proc_state(int(e)) not in ("", "Z", "X", "x"):
            out.append(int(e))
    return out


class IpcError(Exception):
    pass


def ipc(sock: Path, *command, timeout: float = 2.0):
    """Одна команда mpv по JSON IPC; возвращает data или бросает IpcError."""
    rid = secrets.randbelow(1 << 30)
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    deadline = time.monotonic() + timeout
    try:
        s.connect(str(sock))
        s.sendall(json.dumps({"command": list(command), "request_id": rid}).encode() + b"\n")
        buf = b""
        while True:
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if isinstance(msg, dict) and msg.get("request_id") == rid:
                    if msg.get("error") == "success":
                        return msg.get("data")
                    raise IpcError(str(msg.get("error")))
            if time.monotonic() > deadline or len(buf) > 1 << 20:
                raise IpcError("mpv не ответил")
            chunk = s.recv(65536)
            if not chunk:
                raise IpcError("mpv закрыл соединение")
            buf += chunk
    except OSError as e:
        raise IpcError(str(e) or type(e).__name__) from None
    finally:
        s.close()


def socket_notify(event: dict, timeout: float = 5.0) -> bool:
    """1.7.0: событие демону Хизер через $HEATHER_SOCKET: одна JSON-строка {"op": "event", …}
    на соединение, одна строка ответа. Сокета нет — False (ничего не шлём)."""
    path = os.environ.get("HEATHER_SOCKET")
    if not path:
        return False
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(path)
        s.sendall((json.dumps({"op": "event", "module": "music-player", **event},
                              ensure_ascii=False) + "\n").encode())
        buf = b""
        while not buf.endswith(b"\n") and len(buf) < 65536:
            chunk = s.recv(4096)
            if not chunk:
                break
            buf += chunk
        resp = json.loads(buf or b"{}")
        return isinstance(resp, dict) and resp.get("ok") is True
    except (OSError, ValueError):
        return False
    finally:
        s.close()


# ====================================================================== дорожки
def guess_artist(info: dict) -> str:
    return source_artist(info.get("title"), _guess_artist(info))


source_artist = radio.source_artist    # 1.6.4; с 1.7.0 живёт в radio.py


def correct_artist(entry: dict) -> bool:
    """Два подтверждённых ложных совпадения из старой выдачи."""
    artist = radio.artist_key(entry.get("artist"))
    left = radio.title_artist(entry.get("title"))
    known = {("vanilla", "vanillamuffins"), ("entaro", "kentarohaneda")}
    if (artist, radio.artist_key(left)) not in known:
        return False
    entry.setdefault("artist_was", entry["artist"])
    entry["artist"] = left
    return True


def fix_search_attributions(taste: dict) -> int:
    return sum(correct_artist(x) for k in ("likes", "dislikes", "events")
               for x in (taste.get(k) or []) if isinstance(x, dict))


def split_compilations(taste: dict, extra=()) -> int:
    """Remove compilation channels from artist credits."""
    moved = 0
    for field in ("likes", "dislikes", "events"):
        items = taste.get(field)
        if not isinstance(items, list):
            continue
        for x in items:
            if not isinstance(x, dict) or not isinstance(x.get("artist"), str):
                continue
            if not radio.compilation_artist(x["artist"], extra):
                continue
            new = ""
            x.setdefault("artist_was", x["artist"])
            x["artist"] = new
            moved += 1
    return moved


def _guess_artist(info: dict) -> str:
    a = info.get("artist") or info.get("creator")
    if isinstance(a, list):
        a = a[0] if a else ""
    if a:
        return clean(str(a).split(",")[0], 100)
    title = str(info.get("title") or "")
    for sep in (" - ", " – ", " — "):
        if sep in title:
            return clean(title.split(sep, 1)[0], 100)
    ch = str(info.get("channel") or info.get("uploader") or "")
    ch = re.sub(r"\s*-\s*Topic$|VEVO$|\s*\(Official\)$", "", ch, flags=re.I)
    return clean(ch, 100)


def norm_rule(r) -> str:
    """Правило фильтра названий для сравнения: без регистра и лишних пробелов."""
    return " ".join(str(r).casefold().split())


def title_version(raw: dict) -> int:
    """1.6.2: версия списка radio_title_block в config.json. Нет ключа или он не целое ≥ 1 —
    список 1.5.1 (версия 1)."""
    v = raw.get(TITLE_VER_KEY)
    if isinstance(v, int) and not isinstance(v, bool) and v >= 1:
        return v
    return 1


def display(t: dict | None) -> str:
    if not t:
        return "?"
    title = clean(t.get("title"), 160) or clean(t.get("query"), 160) or "без названия"
    artist = clean(t.get("artist"), 100)
    if artist and artist.casefold() not in title.casefold():
        return f"{artist} — {title}"
    return title


def track_key(t: dict) -> str:
    """Ключ для сравнения дорожек без id: «исполнитель название» без пунктуации и регистра."""
    title = str(t.get("title") or t.get("query") or "")
    artist = str(t.get("artist") or "")
    if artist and title.casefold().startswith(artist.casefold()):
        title = title[len(artist):]
    s = f"{artist} {title}".casefold()
    s = re.sub(r"\((?:official|audio|video|lyrics?|hd|hq|remaster(?:ed)?)[^)]*\)|\[[^\]]*\]", " ", s)
    return " ".join(re.findall(r"\w+", s))


def same_track(a: dict, b: dict) -> bool:
    if a.get("id") and b.get("id"):
        return a["id"] == b["id"]
    ka, kb = track_key(a), track_key(b)
    return bool(ka) and ka == kb


def new_uid() -> str:
    return secrets.token_hex(4)


def now_iso(t: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(t))


# ====================================================================== плеер
class Player:
    def __init__(self, state_dir: Path = STATE_DIR, music_dir: Path = MUSIC_DIR,
                 host: Host | None = None, clock=time.time, recording=None,
                 verify_seconds: float = VERIFY_SECONDS, fade_seconds: float = 1.5,
                 sleep_fade: float = 5.0, spawn_watcher: bool = True,
                 app_probe=None, desk_watch: bool = True, mono=time.monotonic,
                 mode_file: Path = MODE_FILE, voice_arg: str = VOICE_ARG, notify=None,
                 yt_gap: float | None = None, catalog_request=None, playback_probe=None, catalog_advisor=None):
        self.state_dir = Path(state_dir).absolute()     # mpv запускается из другой папки
        self.music_dir = Path(music_dir).absolute()
        self.host = host or Host()
        self.catalog_request = catalog_request or recommendations.request
        self.catalog_advisor = catalog_advisor
        self._catalog_advice_at = float("-inf")
        self.playback_probe = playback_probe or self._measure_playback
        # 1.9.0: пауза между обращениями к YouTube. Тесты ставят 0 (в том числе фоновым
        # процессам плеера — через переменную окружения).
        if yt_gap is None:
            try:
                yt_gap = float(os.environ.get("HEATHER_MUSIC_YT_GAP", YT_MIN_GAP))
            except ValueError:
                yt_gap = YT_MIN_GAP
        self.yt_gap = max(0.0, float(yt_gap))
        self.clock = clock
        self.recording = recording or screen_recording
        self.verify_seconds = verify_seconds
        self.fade_seconds = fade_seconds
        self.sleep_fade = sleep_fade
        self.spawn_watcher = spawn_watcher
        # контекст: app_id окна в фокусе (только класс приложения, без заголовка) и простой ввода
        self.app_probe = app_probe or desk.active_app
        self.desk_watch = desk_watch
        self.mono = mono                  # часы для порогов автопаузы (в тестах — подменные)
        self._duck: dict = {"foreign": None, "quiet": None}   # сторож: с какого момента чужой звук / тишина
        self._pos: dict = {}              # сторож: последняя позиция текущей дорожки (для «дослушана»)
        # 1.6.0: голос Хизер. Файл режима приложения (только чтение) и аргумент процесса озвучки
        self.mode_file = Path(mode_file).absolute()
        self.voice_arg = str(voice_arg)
        # 1.7.0: событие Хизер (dict → принято ли демоном); по умолчанию — сокет демона
        # $HEATHER_SOCKET, без него — никуда (тесты подменяют)
        self.notify = notify or socket_notify
        self._voice: dict = {"seen": None, "gone": None}  # сторож: с какого момента голос есть / нет
        self._vgain: float | None = None  # сторож: множитель громкости сейчас (None — как в player.json)
        self._vramp: dict | None = None   # сторож: идущее плавное изменение множителя
        self._mode_seen: dict | None = None     # сторож: последнее чтение файла режима
        self._mode_next = 0.0             # сторож: когда читать файл режима снова (раз в MODE_EVERY)
        # сокет — рядом с tmp/music, не в state/ (heather/tmp/music-player/mpv.sock)
        self.run_dir = self.music_dir.parent / "music-player"
        self.sock = self.run_dir / "mpv.sock"
        self.legacy_sock = self.state_dir / "mpv.sock"     # где он был в версии 1.0.0
        # 1.6.1: то, что должно пережить установку новой версии (она копирует state/ из мастерской)
        self.f_pause_mark = self.run_dir / "pause.json"    # метка автопаузы и паузы на разговор
        self.f_plays = self.run_dir / "plays.json"         # что играло за двое суток
        self._mode_warned: set = set()                     # незнакомые режимы, о которых уже сказано
        self.f_history = self.state_dir / "history.json"
        self.f_player = self.state_dir / "player.json"
        self.f_playlists = self.state_dir / "playlists.json"
        self.f_taste = self.state_dir / "taste.json"
        self.f_context = self.state_dir / "context.json"
        self.f_desk = self.state_dir / "desk.json"
        self.f_log = self.state_dir / "log.txt"
        self.f_mpvlog = self.state_dir / "mpv.log"
        self.f_lock = self.state_dir / ".lock"
        self.f_watch = self.state_dir / "watch.lock"
        self.f_now = self.state_dir / "now.json"
        self.f_ui_job = self.state_dir / "ui-job.lock"    # держит фоновая смена дорожки из панели
        self.f_radio = self.state_dir / "radio.lock"      # подбор радио идёт строго по одному
        self.f_config = self.state_dir / "config.json"    # 1.5.0: настройки автопаузы
        self.f_youtube = self.state_dir / "youtube.json"  # 1.9.0: перерыв YouTube и время обращения
        self.f_starters = self.state_dir / "starters.json"   # 1.10.0: готовые дорожки для старта из тишины
        self.f_catalog = self.state_dir / "radio_catalog.json"
        self.f_radio_unavailable = self.state_dir / "radio_unavailable.json"
        self._prep = False                 # этот процесс пополняет стартовый запас (player.py prepare)
        self.f_mode_warned = self.state_dir / "mode-warned.json"   # 1.6.1: о каких режимах уже написала
        self.f_veins = self.state_dir / "radio_veins.json"         # 1.6.3: жилы поиска радио
        self._filter_logged: dict = {}    # 1.6.2: id отброшенного фильтром → когда записан в журнал
        self._jcache: dict = {}           # now.json раз в секунду: taste/history читаем, только если изменились
        self._artist_results: dict[str, tuple[float, list[dict]]] = {}
        if len(str(self.sock)) > 100:
            raise MusicError("слишком длинный путь к папке состояния для сокета mpv")

    # ------------------------------------------------------------ файлы
    def _dirs(self) -> None:
        self.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.music_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.run_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._drop_legacy_sock()

    def _drop_legacy_sock(self) -> None:
        """Сокет прежней версии в state/, у которого нет живого mpv, — удалить: с ним копирование
        папки модуля падает."""
        try:
            if stat.S_ISSOCK(os.lstat(self.legacy_sock).st_mode) and not mpv_pids(self.legacy_sock):
                os.unlink(self.legacy_sock)
        except OSError:
            pass

    def _lock(self, timeout: float = LOCK_TIMEOUT) -> FileLock:
        self._dirs()
        return FileLock(self.f_lock, timeout)

    def load(self) -> dict:
        st = read_json(self.f_player) or {}
        base = {"volume": DEFAULT_VOLUME, "now": None, "last": None, "queue": [],
                "autoplay": False, "sleep_at": None, "session_at": None, "paused_by": None,
                "note": None, "wait_since": None,
                "ui_error": None,             # чем кончилась фоновая смена дорожки из панели
                # «радио» (music_autoplay): включено ли; поколение (меняется при вкл/выкл и stop —
                # подбор, начатый раньше, в очередь уже не попадёт); счётчики 2:1; сбои подряд
                "radio": False, "radio_epoch": 0, "radio_n": 0, "radio_triple": [],
                "radio_fails": 0, "radio_retry_at": None, "radio_wait": None, "radio_request": 0,
                # 1.5.0: автопауза. paused_by == "auto" — пауза из-за чужого звука, тогда
                # auto_paused = {reason, at, track}: почему, когда (время на часах) и started_at
                # дорожки, которую поставили на паузу. duck_hold — музыку включили или продолжили
                # с force поверх звука хозяина: пока его звук не стихнет, автопаузы нет.
                "auto_paused": None, "duck_hold": False,
                # 1.6.0: голос Хизер. paused_by == "voice" — пауза на режим «голос↔голос», тогда
                # voice_paused = true и voice_pause = {at, track, mode, src, source}. voice_hold —
                # музыку продолжили или включили с force во время разговора: до его конца паузы на
                # него нет. voice_ducked — музыка приглушена на её голос (громкость mpv = volume ×
                # voice_duck_level). voice_manual = {at} — music_voice_mode on (режим вручную).
                "voice_paused": False, "voice_pause": None, "voice_hold": False,
                "voice_ducked": False, "voice_manual": None}
        base.update({k: v for k, v in st.items() if k in base})
        try:
            base["volume"] = max(0, min(MAX_VOLUME, int(base["volume"])))
        except (TypeError, ValueError):
            base["volume"] = DEFAULT_VOLUME
        if not isinstance(base["queue"], list):
            base["queue"] = []
        base["queue"] = [e for e in base["queue"] if isinstance(e, dict) and e.get("uid")]
        for k in ("now", "last"):
            if not isinstance(base[k], dict):
                base[k] = None
        if not isinstance(base["ui_error"], str):
            base["ui_error"] = None
        base["radio"] = base["radio"] is True
        for k in ("radio_epoch", "radio_n", "radio_fails", "radio_request"):
            if not isinstance(base[k], int) or isinstance(base[k], bool):
                base[k] = 0
        if not isinstance(base["radio_triple"], list):
            base["radio_triple"] = []
        for k in ("radio_retry_at", "radio_wait", "sleep_at", "session_at", "wait_since"):
            if not isinstance(base[k], (int, float)) or isinstance(base[k], bool):
                base[k] = None
        if base["paused_by"] not in ("heather", "recording", "auto", "voice"):
            base["paused_by"] = None
        ap = base["auto_paused"]
        if base["paused_by"] != "auto":
            base["auto_paused"] = None
        elif not (isinstance(ap, dict) and isinstance(ap.get("at"), (int, float))
                  and not isinstance(ap.get("at"), bool)):
            # испорченная запись автопаузы — считаем паузу ручной: сама она тогда не снимется
            base["paused_by"], base["auto_paused"] = "heather", None
        else:
            base["auto_paused"] = {"reason": clean(ap.get("reason"), 200), "at": float(ap["at"]),
                                   "track": ap.get("track")}
        base["duck_hold"] = base["duck_hold"] is True
        vp = base["voice_pause"]
        if base["paused_by"] != "voice":
            base["voice_pause"] = None
        elif not (isinstance(vp, dict) and self._num_ok(vp.get("at"))):
            # испорченная запись паузы на разговор — считаем паузу ручной: сама она не снимется
            base["paused_by"], base["voice_pause"] = "heather", None
        else:
            base["voice_pause"] = {"at": float(vp["at"]), "track": vp.get("track"),
                                   "mode": clean(vp.get("mode"), 20) or None,
                                   "src": clean(vp.get("src"), 10) or None,
                                   "source": "manual" if vp.get("source") == "manual" else "file"}
        base["voice_paused"] = base["paused_by"] == "voice"
        for k in ("voice_hold", "voice_ducked"):
            base[k] = base[k] is True
        vm = base["voice_manual"]
        base["voice_manual"] = {"at": float(vm["at"])} if isinstance(vm, dict) and self._num_ok(vm.get("at")) \
            else None
        return base

    @staticmethod
    def _num_ok(v) -> bool:
        return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)

    def _radio_off(self, st: dict) -> None:
        """Под замком: выключить «радио» в состоянии: подбор в работе отменяется (новое
        поколение), его дорожки уходят из очереди и с диска (то, что Хизер поставила сама,
        остаётся)."""
        self._starters_add([e for e in st["queue"] if e.get("radio")])   # 1.10.0: на следующий старт
        self._radio_drop(st)
        st.update(radio=False, radio_epoch=int(st.get("radio_epoch") or 0) + 1, radio_n=0,
                  radio_triple=[], radio_fails=0, radio_retry_at=None, radio_wait=None)

    # ------------------------------------------------------------ стартовый запас (1.10.0)
    def load_starters(self) -> list[dict]:
        """Готовые дорожки для старта из тишины: записи запаса радио, чьи файлы лежат на диске."""
        raw = (read_json(self.f_starters) or {}).get("tracks")
        out, seen = [], set()
        for e in raw if isinstance(raw, list) else []:
            if not isinstance(e, dict) or not isinstance(e.get("id"), str) or e["id"] in seen:
                continue
            if e.get("radio") not in ("liked", "explore") or not self._cached(e["id"]):
                continue
            if not radio.single_track(e.get("found") or e.get("title"), self._entry_duration(e)):
                continue
            seen.add(e["id"])
            out.append(e)
        return out[:STARTERS_MAX]

    def _save_starters(self, tracks: list) -> None:
        try:
            self._dirs()
            write_json(self.f_starters, {"tracks": tracks[:STARTERS_MAX]})
        except OSError:
            pass

    def _starters_add(self, entries: list) -> int:
        """Скачанные дорожки запаса радио — в стартовый запас (а не с диска). → сколько добавлено."""
        cur = self.load_starters()
        have = {e["id"] for e in cur}
        trial = self._similarity_trial()
        artists = Counter(radio.rotation_key(radio.artist_key(e.get("artist"))) for e in cur)
        n = 0
        for e in entries:
            if len(cur) >= STARTERS_MAX:
                break
            if not isinstance(e, dict) or not isinstance(e.get("id"), str) or e["id"] in have:
                continue
            if e.get("radio") not in ("liked", "explore") or not self._cached(e["id"]):
                continue
            artist = radio.rotation_key(radio.artist_key(e.get("artist")))
            if trial and artists[artist] >= RADIO_RESERVE_PER_ARTIST:
                continue
            cur.append({k: e[k] for k in ("uid", "title", "query", "id", "artist", "artist_key", "radio",
                                          "tags", "found", "added", "vein", "duration", "catalog_match",
                                          *RECORDING_FIELDS, *RECOMMENDATION_FIELDS) if e.get(k) is not None})
            have.add(e["id"])
            artists[artist] += 1
            n += 1
        if n:
            self._save_starters(cur)
            self.log("starters", f"оставила на следующий старт: {n} (всего {len(cur)})")
        return n

    def _starters_remove(self, vid) -> None:
        cur = self.load_starters()
        left = [e for e in cur if e["id"] != vid]
        if len(left) != len(cur) or not self.f_starters.exists():
            self._save_starters(left)

    def _starter_candidates(self, ctx: radio.Context) -> list[dict]:
        """Стартовый запас как кандидаты подбора: без «не зашло», не звучавшие за неделю, только
        те, кого пускают правила разнообразия. Негодные (уже прозвучали, «не зашло») выбывают."""
        out = []
        for e in self.load_starters():
            artist = clean(e.get("artist"), 100)
            k = e.get("artist_key") or radio.artist_key(artist)
            title = clean(e.get("title") or e.get("found"), 200)
            track = {**e, "title": title, "artist": artist, "duration": self._entry_duration(e)}
            if (ctx.recently_played(track) or ctx.disliked_track(track) or not k
                    or not radio.single_track(title, track["duration"])):
                self._starters_remove(e["id"])
                continue
            if not ctx.can_play(k):
                continue                     # сейчас нельзя (тот же исполнитель подряд) — пригодится позже
            out.append({**track, "artist_key": k,
                        "kind": e["radio"], "query": e.get("query") or f"{artist} {title}".strip(),
                        "tags": list(e.get("tags") or [])[:5], "vein": e.get("vein")})
        return sorted(out, key=ctx.rank)

    def spawn_prepare(self) -> None:
        """В тишине пополнить стартовый запас отдельным процессом (не ждём его)."""
        if not self.spawn_watcher or len(self.load_starters()) >= STARTERS_MIN:
            return
        try:
            self.host.spawn([sys.executable, "-I", str(MODULE_DIR / "player.py"), "prepare",
                             "--state-dir", str(self.state_dir), "--music-dir", str(self.music_dir),
                             "--mode-file", str(self.mode_file), "--voice-arg", self.voice_arg],
                            cwd=str(self.state_dir))
        except OSError as e:
            self.log("starters", f"пополнение не запустилось: {e}")

    def prepare(self, want: int = STARTERS_MIN, tries: int = PREPARE_TRIES) -> int:
        """Пополнить стартовый запас до want дорожек: подбор по правилам радио, без проигрывания.
        Идёт, только пока музыка молчит (в сеансе запас радио делает то же сам). → сколько в запасе."""
        self._prep = True
        try:
            for _ in range(max(1, tries)):
                if len(self.load_starters()) >= want or self.alive() or self.recording():
                    break
                ok, why = self._radio_pick_safe()
                if not ok:
                    self.log("starters", f"подбор не удался: {clean(why, 200)}")
                    if "подбор уже идёт" in why or self.yt_blocked():
                        break
        finally:
            self._prep = False
        return len(self.load_starters())

    # ------------------------------------------------------------ запас радио (1.4.0)
    @staticmethod
    def _slot(e: dict) -> tuple[int, list] | None:
        """Счётчики 2:1 перед подбором этой записи (radio_slot) или None (запись 1.3.0)."""
        s = e.get("radio_slot")
        if isinstance(s, list) and len(s) == 2 and isinstance(s[0], int) and not isinstance(s[0], bool) \
                and isinstance(s[1], list):
            return s[0], [k for k in s[1] if isinstance(k, str)]
        return None

    def _radio_drop(self, st: dict, pred=None) -> list[dict]:
        """Под замком: убрать из очереди радийные записи (все или те, где pred(e)); ручные не
        трогаются. Счётчики «две любимых, одна новая» откатываются к месту первой убранной и
        заново проходят оставшиеся радийные — так тройка считается по тому, что правда сыграет.
        Скачанное убранных удаляется сразу, если та же дорожка не стоит в очереди и не играет."""
        removed = [e for e in st["queue"] if e.get("radio") and (pred is None or pred(e))]
        if not removed:
            return []
        gone = {id(e) for e in removed}
        st["queue"] = [e for e in st["queue"] if id(e) not in gone]
        slots = [s for s in (self._slot(e) for e in removed) if s]
        if slots:
            n, triple = min(slots, key=lambda s: s[0])
            later = sorted(((self._slot(e), e) for e in st["queue"] if e.get("radio") and self._slot(e)),
                           key=lambda p: p[0][0])
            for (n0, _), e in later:
                if n0 < n:
                    continue
                e["radio_slot"] = [n, list(triple)]
                n, triple = radio.advance_counters(n, triple, {
                    "kind": e.get("radio"), "artist_key": e.get("artist_key") or radio.artist_key(e.get("artist"))})
            st["radio_n"], st["radio_triple"] = n, triple
        self._forget_files(st, removed)
        self.log("radio buffer", "убрала из запаса: " + "; ".join(display(e) for e in removed[:5]))
        return removed

    def _forget_files(self, st: dict, entries: list) -> int:
        """Под замком: удалить скачанное этих записей (файл и .meta.json прямо в tmp/music), если
        та же дорожка не играет, не была последней и не стоит в очереди. Недокачанное (.part) не
        трогается: его может писать идущая загрузка."""
        keep = {e["id"] for e in self.load_starters()}      # 1.10.0: стартовый запас не трогаем
        for t in [st.get("now"), st.get("last")] + list(st.get("queue") or []):
            if isinstance(t, dict) and t.get("id"):
                keep.add(str(t["id"]))
        ids = {str(e["id"]) for e in entries if isinstance(e, dict) and isinstance(e.get("id"), str)
               and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", e["id"])} - keep
        if not ids:
            return 0
        removed = 0
        try:
            found = list(os.scandir(self.music_dir))
        except OSError:
            return 0
        for d in found:
            if d.name.split(".", 1)[0] not in ids or d.name.endswith((".part", ".ytdl")):
                continue
            try:
                s = d.stat(follow_symlinks=False)
                if stat.S_ISREG(s.st_mode) or stat.S_ISLNK(s.st_mode):
                    os.unlink(d.path)
                    removed += 1
            except OSError:
                continue
        return removed

    def _radio_tidy(self, st: dict) -> list[dict]:
        """Под замком: проверить радийный запас по реальной последовательности (история с
        текущей, очередь по порядку) и убрать то, что теперь нарушает правила: «не зашло»,
        исполнитель третий подряд или четвёртый из 12, повтор. Вызывается, когда
        последовательность меняется: ручная запись в очереди, новая дорожка, «не зашло»."""
        trial = st["radio"] and self._similarity_trial()
        starters = self.load_starters() if trial else []
        if not starters and not any(e.get("radio") for e in st["queue"]):
            return []
        taste, history, t = self.load_taste(), self.load_history(), self.clock()
        ctx = radio.Context(taste, history, [], t, current=st["now"],
                            compilation_keys=self.compilation_keys(), singles=True, avoid_artist_cycles=trial)
        pf = self._radio_preferences(taste, history, t, None)
        keep = []
        artists = Counter()
        for entry in starters:
            key = radio.rotation_key(radio.artist_key(entry.get("artist")))
            if (artists[key] >= RADIO_RESERVE_PER_ARTIST or ctx.recently_played(entry)
                    or ctx.disliked_track(entry) or pf.radio_avoided_genre(entry)
                    or (entry.get("vein") != "courage" and pf.radio_rejected(entry))):
                continue
            keep.append(entry)
            artists[key] += 1
        if len(keep) != len(starters):
            self._save_starters(keep)
        bad = set()
        for e in st["queue"]:
            if not e.get("radio"):
                continue
            if genre := pf.radio_avoided_genre(e):
                self.log("radio genre", f"из запаса убрала «{display(e)}»: {genre}")
                bad.add(str(e.get("uid")))
            elif trial and e.get("vein") != "courage" and pf.radio_rejected(e):
                bad.add(str(e.get("uid")))
            elif not radio.single_title(e.get("title")) or not radio.single_title(e.get("found")):
                bad.add(str(e.get("uid")))
            elif (duration := self._entry_duration(e)) is not None and not radio.single_track(e.get("title"), duration):
                bad.add(str(e.get("uid")))
        eligible = [e for e in st["queue"] if str(e.get("uid")) not in bad]
        sequence_bad = set(radio.check_queue(ctx, eligible))
        if trial and sequence_bad:
            # Разнообразие зависит от позиции. При сдвиге очереди сохраняем годный файл в резерве.
            self._starters_add([e for e in eligible if str(e.get("uid")) in sequence_bad
                                and not (ctx.recently_played(e) or ctx.disliked_track(e))])
        bad.update(sequence_bad)
        return self._radio_drop(st, lambda e: str(e.get("uid")) in bad)

    def _radio_preferences(self, taste: dict, history: list, t: float, context: dict | None, event=None) -> prefs.Prefs:
        if event:
            events = taste.get("events")
            taste = {**taste, "events": [*(events if isinstance(events, list) else []), {**event, "ctx": context}]}
        pools = (self._json_cached(self.f_catalog) or {}).get("pools")
        return prefs.Prefs(taste, t, context, history=history, pools=pools if isinstance(pools, dict) else {})

    def _radio_reorder(self, st: dict, taste: dict, t: float, context: dict, event=None) -> bool:
        """Под замком: повысить более подходящий трек в начале радийного запаса."""
        q = st["queue"]
        end = next((i for i, e in enumerate(q) if not e.get("radio")), len(q))
        if not st["radio"] or end < 2:
            return False
        history = self.load_history()
        if event and event.get("kind") == "variety":
            taste = {**taste, "rotation_break": event}
            event = None
        pf = self._radio_preferences(taste, history, t, context, event)
        ctx = radio.Context(taste, history, [], t, current=st["now"],
                            compilation_keys=self.compilation_keys(), singles=True,
                            avoid_artist_cycles=self._similarity_trial())
        head_score = pf.radio_feedback(q[0])
        head_pressure = ctx.vein_pressure(q[0])
        previous = radio.rotation_key(radio.artist_key((st["now"] or st["last"] or {}).get("artist")))
        repeat_artist = ctx.avoid_artist_cycles and previous and previous == radio.rotation_key(
            radio.artist_key(q[0].get("artist")))
        options = []
        for i, entry in enumerate(q[1:end], start=1):
            score = pf.radio_feedback(entry)
            changes_artist = bool(repeat_artist and radio.rotation_key(radio.artist_key(entry.get("artist"))) != previous)
            relief = head_pressure - ctx.vein_pressure(entry)
            if changes_artist or relief > 0 or (relief == 0 and score >= head_score + QUEUE_PROMOTION):
                options.append((changes_artist, relief, score, i))
        for _, _, _, i in sorted(options, key=lambda option: (-option[0], -option[1], -option[2])):
            proposed = [q[i], *q[:i], *q[i + 1:]]
            if not self._cached(q[i].get("id")) or radio.check_queue(ctx, proposed):
                continue
            # Слоты следуют за порядком воспроизведения, чтобы удаление записи могло откатить счётчики.
            moved_slots = [self._slot(e) for e in q[:i + 1]]
            if any(moved_slots) and not all(moved_slots):
                continue
            if all(moved_slots):
                n, triple = moved_slots[0]
                slotted = [e for e in proposed if e.get("radio") and self._slot(e)]
                for e in slotted:
                    e["radio_slot"] = [n, list(triple)]
                    picked = {"kind": e["radio"], "artist_key": e.get("artist_key") or radio.artist_key(e.get("artist"))}
                    n, triple = radio.advance_counters(n, triple, picked)
                st["radio_n"], st["radio_triple"] = n, triple
            st["queue"] = proposed
            return True
        return False

    def radio_title_purge(self) -> list[dict]:
        """1.6.1: при старте сторожа — убрать из запаса радио дорожки, чьи названия (подпись из
        выдачи или то, что скачалось) попадают под нынешний фильтр radio_title_block: их могли
        подобрать до фильтра или до его правки. Ручные записи очереди не трогаются. Счётчики
        «две любимых, одна новая» откатываются как при «не зашло», файлы убранных удаляются.
        → убранные записи."""
        titles, _ = self.title_rules()
        if not titles.rules:
            return []                    # фильтр выключен хозяином — убирать нечего
        try:
            with self._lock(timeout=5.0):
                st = self.load()
                if not any(e.get("radio") for e in st["queue"]):
                    return []
                why: dict = {}

                def bad(e: dict) -> bool:
                    # 1.7.0: мягко — у альбома и OST, у записей «в любимой стороне» и по меткам
                    soft = e.get("radio") == "liked" or str(e.get("vein") or "").startswith("tag:")
                    catalogued = bool(e.get("recording_mbid") or e.get("catalog_id"))
                    rule = (titles.match(e.get("title"), soft=soft or radio.soft_title(e.get("title")),
                                         catalogued=catalogued)
                            or titles.match(e.get("found"), soft=soft or radio.soft_title(e.get("found")),
                                            catalogued=catalogued))
                    if rule:
                        why[str(e.get("uid"))] = rule
                    return bool(rule)

                removed = self._radio_drop(st, bad)
                if removed:
                    self.save(st)
                    self._publish_locked(st)
        except Busy:
            return []                    # занято — сверю при следующем старте сторожа
        if removed:
            self.log("radio purge", "по фильтру названий: " + "; ".join(
                f"{display(e)} ({why.get(str(e.get('uid')), '?')})" for e in removed[:5]))
        return removed

    def _radio_ready(self, st: dict) -> int:
        """Сколько радийных дорожек в очереди уже скачаны (now.json: radio_buffer)."""
        return len(self._cached_files({e["id"] for e in st["queue"] if e.get("radio")
                                       and isinstance(e.get("id"), str)}))

    def _entry_duration(self, entry: dict) -> float | None:
        duration = entry.get("duration")
        vid = entry.get("id")
        if not self._num_ok(duration) and isinstance(vid, str) and radio.MEDIA_ID_RE.fullmatch(vid):
            duration = (self._json_cached(self.music_dir / f"{vid}.meta.json") or {}).get("duration")
        return float(duration) if self._num_ok(duration) and duration > 0 else None

    def _ready_seconds(self, entries: list[dict]) -> float:
        files = self._cached_files({e.get("id") for e in entries if isinstance(e.get("id"), str)})
        total = 0.0
        for entry in entries:
            if not isinstance(entry.get("id"), str) or entry["id"] not in files:
                break  # очередь играет в порядке записей
            total += self._entry_duration(entry) or 0
        return total

    def _radio_buffer_full(self, queue: list[dict]) -> bool:
        if self._similarity_trial():
            ready = self._radio_ready({"queue": queue})
            return (len(queue) >= QUEUE_MAX or ready >= RADIO_BUFFER_MAX
                    or (ready >= RADIO_QUEUE_BEFORE_RESERVE and self._ready_seconds(queue) >= RADIO_BUFFER_SECONDS))
        return (len(queue) >= QUEUE_MAX or sum(bool(e.get("radio")) for e in queue) >= RADIO_BUFFER_MAX
                or (len(queue) >= RADIO_BUFFER and self._ready_seconds(queue) >= RADIO_BUFFER_SECONDS))

    def _similarity_trial(self) -> bool:
        return (self._json_cached(self.f_config) or {}).get("radio_similarity_trial") is True

    def _needs_ready_reserve(self, st: dict) -> bool:
        if not self._similarity_trial():
            return False
        ready = self._radio_ready(st)
        target = RADIO_READY_RESERVE if ready >= RADIO_QUEUE_BEFORE_RESERVE else RADIO_QUEUE_LOW_WATER
        return (ready >= RADIO_QUEUE_LOW_WATER and (ready >= RADIO_QUEUE_BEFORE_RESERVE or not st["radio_fails"])
                and len(self.load_starters()) < target)

    @staticmethod
    def _request_radio_refill(st: dict) -> None:
        st["radio_request"] += 1
        st["radio_retry_at"] = None

    @staticmethod
    def _radio_filled(st: dict) -> None:
        st.update(radio_fails=0, radio_retry_at=None)
        if str(st["note"] or "").startswith("Радио не нашло"):
            st["note"] = None
        if st["ui_error"] == RADIO_RESERVE_ERROR:
            st["ui_error"] = None

    def _take_ready_radio(self, st: dict, *, reserve_only: bool = False) -> bool:
        """Под замком добавить готовую запись из резерва или уже проверенной библиотеки."""
        t = self.clock()
        taste, history = self.load_taste(), self.load_history()
        pf = self._radio_preferences(taste, history, t, None)
        titles, _ = self.title_rules()
        ctx = radio.Context(taste, history, st["queue"], t, current=st["now"], prefs=pf, singles=True,
                            titles=titles, compilation_keys=self.compilation_keys(),
                            avoid_artist_cycles=self._similarity_trial())

        starters = self._starter_candidates(ctx)
        starters.sort(key=lambda c: (not pf.radio_familiar(c), not (c.get("recording_mbid") or c.get("catalog_id"))))
        candidate = None
        for c in starters:
            title = c.get("found") or c["title"]
            catalogued = bool(c.get("recording_mbid") or c.get("catalog_id"))
            if not (catalogued or c.get("audio_key") or radio._play_keys(c) & pf.exact_likes):
                continue
            if (not self._cached(c.get("id")) or not radio.single_track(title, c["duration"])
                    or titles.match(title, soft=True, catalogued=catalogued) or ctx.is_compilation(c["artist"])
                    or pf.radio_avoided_genre(c) or (c.get("vein") != "courage" and pf.radio_rejected(c))):
                continue
            candidate = c
            break
        if candidate is None and not reserve_only:
            candidate = next(iter(self._library_candidates(ctx, familiar_only=True, fingerprinted=True)), None)
        if candidate is None:
            return False
        n, triple = st["radio_n"], st["radio_triple"]
        entry = {**candidate, "uid": new_uid(), "radio": candidate["kind"], "radio_slot": [n, list(triple)],
                 "why": "радио, готовый резерв"}
        st["queue"].append(entry)
        st["radio_n"], st["radio_triple"] = radio.advance_counters(n, triple, candidate)
        self._radio_filled(st)
        self.save(st)
        self._starters_remove(entry["id"])
        self.log("radio ready", f"из запаса: {display(entry)}")
        return True

    def save(self, st: dict) -> None:
        self._dirs()
        write_json(self.f_player, st)
        self._mark_pause(st)

    # ------------------------------------------------------------ метка паузы (1.6.1)
    @staticmethod
    def _pause_record(st: dict) -> tuple[str, dict] | None:
        """("auto", auto_paused) или ("voice", voice_pause), если музыка на такой паузе."""
        if st.get("paused_by") == "auto" and isinstance(st.get("auto_paused"), dict):
            return "auto", st["auto_paused"]
        if st.get("paused_by") == "voice" and isinstance(st.get("voice_pause"), dict):
            return "voice", st["voice_pause"]
        return None

    def _mark_pause(self, st: dict) -> None:
        """Под замком, вместе с player.json: метка автопаузы / паузы на разговор вне state/
        (её не откатит установка новой версии). Паузы такой нет — метки нет. Сбой записи музыку
        не трогает: флаг всё равно лежит в player.json."""
        rec = self._pause_record(st)
        now = st.get("now") if isinstance(st.get("now"), dict) else None
        try:
            if rec and now:
                write_json(self.f_pause_mark, {
                    "paused_by": rec[0], "record": rec[1], "pid": now.get("pid"),
                    "file": now.get("file"), "started_at": now.get("started_at"), "version": VERSION})
            elif os.path.lexists(self.f_pause_mark):
                os.unlink(self.f_pause_mark)
        except OSError:
            pass

    def _pause_mark(self) -> dict | None:
        """Метка паузы, если она есть и цела: {paused_by, record, pid, file, started_at}."""
        try:
            if not os.path.lexists(self.f_pause_mark):
                return None
        except OSError:
            return None
        d = read_json(self.f_pause_mark)
        if not d or d.get("paused_by") not in ("auto", "voice") or not isinstance(d.get("record"), dict) \
                or not self._num_ok(d["record"].get("at")):
            return None
        return d

    def _flag_for(self, st: dict, track_file: str, pid: int, same: bool) -> tuple[str, dict] | None:
        """Флаг паузы для mpv (pid, файл), который стоит на паузе: из player.json — если там та же
        дорожка (или дорожки нет вовсе), иначе из метки вне state/ — если в ней тот же pid и файл.
        → ("auto"|"voice", запись) или None."""
        rec = self._pause_record(st)
        if rec and (same or not st["now"]):
            return rec
        mark = self._pause_mark()
        if mark and mark.get("pid") == pid and str(mark.get("file") or "") == str(track_file):
            return mark["paused_by"], mark["record"]
        return None

    def _pause_from_flag(self, kind: str, rec: dict, track_at, mi: dict | None = None) -> dict:
        """Поля состояния для паузы kind по сохранённой записи; track — новая отметка дорожки."""
        at = float(rec["at"])
        if kind == "auto":
            return {"paused_by": "auto", "auto_paused": {
                "reason": clean(rec.get("reason"), 200) or "у хозяина играло своё", "at": at,
                "track": track_at}, "voice_paused": False, "voice_pause": None}
        mi = mi or {}
        return {"paused_by": "voice", "voice_paused": True, "auto_paused": None, "voice_pause": {
            "at": at, "track": track_at, "mode": clean(rec.get("mode") or mi.get("mode"), 20) or None,
            "src": clean(rec.get("src") or mi.get("src"), 10) or None,
            "source": "manual" if rec.get("source") == "manual" else "file"}}

    def _adopted_pause(self, st: dict, track_file: str, pid: int, same: bool, track_at,
                       t: float, inputs: list | None) -> tuple[dict, str]:
        """Под замком: какой будет пауза подхваченного mpv, который стоит на паузе.
        1) Флаг автопаузы / паузы на разговор (player.json или метка) — сохраняется: дальше всё
           идёт обычным порядком (звук хозяина стих на duck_resume_s — продолжу; разговор кончился
           — продолжу).
        2) Флага нет, но идёт голосовой разговор — пауза на разговор; играет его звук (и автопауза
           включена) — автопауза.
        3) Иначе — ручная, как раньше: сама не продолжу. → (поля состояния, слова для заметки)."""
        flag = self._flag_for(st, track_file, pid, same)
        if flag:
            kind, rec = flag
            return self._pause_from_flag(kind, rec, track_at), (
                "на автопаузе — продолжу сама, когда его звук стихнет" if kind == "auto" else
                "на паузе из-за голосового разговора — продолжу сама, когда он кончится")
        if self.talk_active(st):
            mi = self.voice_mode(st)
            return self._pause_from_flag("voice", {"at": t, "mode": mi["mode"], "src": mi["src"],
                                                   "source": mi["source"]}, track_at), \
                "на паузе: идёт голосовой разговор — продолжу сама, когда он кончится"
        if self.config()["duck"] and inputs:
            active = self.duck_sources(inputs, pid)
            if active:
                return self._pause_from_flag("auto", {"at": t, "reason": "подхватила на паузе, у хозяина "
                                                      "играет своё: " + ", ".join(active[:3])}, track_at), \
                    "на автопаузе — у хозяина играет своё, продолжу сама, когда стихнет"
        return {"paused_by": "heather", "auto_paused": None, "voice_paused": False, "voice_pause": None}, \
            "на паузе (ручной — сама не продолжу)"

    def _restore_marked_pause(self, st: dict) -> bool:
        """Под замком, в шаге сторожа: записанный mpv жив и стоит на паузе, а в player.json паузы
        нет (его откатила установка новой версии) — вернуть флаг из метки, если она про этот же
        mpv (pid и файл). → поменялось ли состояние."""
        now = st["now"]
        if not now or st["paused_by"] is not None:
            return False
        mark = self._pause_mark()
        if not mark or mark.get("pid") != now.get("pid") or str(mark.get("file") or "") != str(now.get("file") or ""):
            return False
        try:
            if not self.ipc("get_property", "pause", timeout=1.0):
                return False         # играет — значит, паузу уже сняли; метку уберёт следующий save
        except IpcError:
            return False
        st.update(self._pause_from_flag(mark["paused_by"], mark["record"], now.get("started_at")))
        self.save(st)
        self._publish_locked(st)
        self.log("pause restored", "автопауза" if mark["paused_by"] == "auto" else "пауза на разговор")
        return True

    def load_playlists(self) -> dict:
        d = read_json(self.f_playlists) or {}
        pl = d.get("playlists")
        return pl if isinstance(pl, dict) else {}

    def _plays_of(self, path: Path) -> list:
        d = read_json(path) or {}
        plays = d.get("plays")
        return [x for x in plays if isinstance(x, dict) and self._num_ok(x.get("t"))] \
            if isinstance(plays, list) else []

    @staticmethod
    def _play_key(x: dict) -> tuple:
        return round(float(x["t"]), 1), str(x.get("id") or ""), str(x.get("title") or "")

    def load_history(self) -> list:
        """Что играло, по времени: history.json и (1.6.1) журнал вне state/ — объединены без
        повторов. Так правило недели не забывается, даже если history.json откатили к старому
        снимку. 1.6.5: всё за 14 дней — без обрезки по числу (_trim_plays)."""
        seen, out = set(), []
        for x in self._plays_of(self.f_history) + self._plays_of(self.f_plays):
            k = self._play_key(x)
            if k not in seen:
                seen.add(k)
                correct_artist(x)
                out.append(x)
        out.sort(key=lambda x: float(x["t"]))
        return self._trim_plays(out, self.clock())

    @staticmethod
    def _trim_plays(plays: list, now: float) -> list:
        """1.6.5: plays по времени → что хранить: всё не старше HISTORY_KEEP (14 дней) и из более
        старых — последние, пока всего не больше HISTORY_MAX. Предел HISTORY_HARD_MAX — только
        от порчи файла (за 14 дней столько не наиграть)."""
        edge = now - HISTORY_KEEP
        recent = [x for x in plays if float(x["t"]) >= edge]
        old = [x for x in plays if float(x["t"]) < edge]
        keep_old = max(0, HISTORY_MAX - len(recent))
        return ((old[-keep_old:] if keep_old else []) + recent)[-HISTORY_HARD_MAX:]

    def _played_since(self, vid: str | None, since: float) -> bool:
        """Есть ли в истории звучание ролика vid не раньше since (сравнение по id)."""
        return bool(vid) and any(str(x.get("id") or "") == vid and float(x["t"]) >= since
                                 for x in self.load_history())

    def load_back(self) -> list:
        """Стек «назад» (history.json, поле back): прежние дорожки, последняя — в конце. Текущей
        в нём нет: она попадает туда, когда включается следующая."""
        d = read_json(self.f_history) or {}
        back = d.get("back")
        if not isinstance(back, list):
            return []
        return [x for x in back if isinstance(x, dict) and (x.get("id") or x.get("query"))][-BACK_MAX:]

    @staticmethod
    def _back_entry(t: dict) -> dict:
        """Запись стека «назад» из дорожки (now/last): чем найти её снова и как подписать."""
        vid = t.get("id") if isinstance(t.get("id"), str) and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", t["id"]) else None
        tags = [clean(x, 30) for x in t["tags"] if clean(x, 30)][:5] if isinstance(t.get("tags"), list) else []
        return {"id": vid, "title": clean(t.get("title"), 200), "artist": clean(t.get("artist"), 100),
                "query": clean(t.get("query"), 200) or None, "tags": tags, "duration": t.get("duration"),
                "loop": bool(t.get("loop")), "t": t.get("started_at")}

    def _record_play(self, track: dict, source: str, kind: str | None, t: float,
                     push: dict | None = None, drop_t=None) -> None:
        """Под замком состояния: дописать дорожку в историю (14 дней целиком, _trim_plays) и
        поправить стек «назад»: push — прежняя дорожка уходит в стек, drop_t — убрать из стека
        запись, к которой вернулись (music_prev). Один файл — одна запись."""
        d = read_json(self.f_history) or {}
        plays = self.load_history()
        vid = track.get("id")
        identity = {k: track[k] for k in (*RECORDING_FIELDS, *RECOMMENDATION_FIELDS) if track.get(k) is not None}
        if identity and isinstance(vid, str) and radio.MEDIA_ID_RE.fullmatch(vid):
            path = self.music_dir / f"{vid}.meta.json"
            meta = read_json(path)
            if meta is not None and any(meta.get(k) != v for k, v in identity.items()):
                try:
                    write_json(path, {**meta, **identity})
                except OSError:
                    pass
        back = self.load_back()
        plays.append({**identity, **{k: track[k] for k in ("found", "vein") if track.get(k)},
                      "t": t, "id": track.get("id"), "title": clean(track.get("title"), 200),
                      "artist": clean(track.get("artist"), 100), "source": source, "kind": kind,
                      "duration": track.get("duration"),
                      "album": source != "radio" and radio.is_album(track.get("title"), track.get("duration"))})
        if drop_t is not None:
            for i in range(len(back) - 1, -1, -1):
                if back[i].get("t") == drop_t:
                    del back[i]
                    break
        if push and (push.get("id") or push.get("query")) and \
                not (back and push.get("t") is not None and back[-1].get("t") == push.get("t")):
            back.append(push)
        plays.sort(key=lambda x: float(x["t"]))
        plays = self._trim_plays(plays, max(t, self.clock()))
        out = {k: v for k, v in d.items() if k not in ("plays", "back")}   # чужие поля не теряем
        out.update(plays=plays, back=back[-BACK_MAX:])
        try:
            write_json(self.f_history, out)
        except OSError:
            pass
        self._mirror_plays(plays, max(t, self.clock()))

    def _mirror_plays(self, plays: list, now: float) -> None:
        """1.6.1: журнал вне state/ (его установка не откатывает); 1.6.5 — за 14 дней."""
        edge = now - PLAYS_KEEP
        try:
            self._dirs()
            write_json(self.f_plays, {"plays": [x for x in plays if float(x["t"]) >= edge][-PLAYS_MIRROR_MAX:]})
        except OSError:
            pass

    def load_taste(self) -> dict:
        d = read_json(self.f_taste)
        if d is None:
            d = json.loads(json.dumps(SEED_TASTE))
            try:
                self._dirs()
                write_json(self.f_taste, d)
            except OSError:
                pass
        for k in ("likes", "dislikes"):
            if not isinstance(d.get(k), list):
                d[k] = []
            d[k] = [x for x in d[k] if isinstance(x, dict)]
        return d

    # ------------------------------------------------------------ контекст и сигналы вкуса
    def load_context(self) -> dict | None:
        """Контекст, который сообщила Хизер (music_context), если срок ещё не вышел. Истёкший
        не действует (файл убирает следующий music_context)."""
        d = read_json(self.f_context)
        if not d:
            return None
        try:
            until = float(d.get("until"))
        except (TypeError, ValueError):
            return None
        if self.clock() >= until:
            return None
        tags = [prefs.ctx_tag_key(x) for x in (d.get("tags") or []) if isinstance(x, str)]
        return {"tags": [x for x in tags if x][:CONTEXT_TAGS_MAX], "note": clean(d.get("note"), 200) or None,
                "set_at": d.get("set_at"), "until": until}

    def context_now(self, t: float | None = None, st: dict | None = None) -> dict:
        """Контекст сейчас: время, день недели, метки Хизер, app_id окна в фокусе (только класс
        приложения), был ли ввод, идёт ли таймер сна. Ничего другого с экрана не берётся."""
        t = self.clock() if t is None else t
        st = self.load() if st is None else st
        c = self.load_context()
        try:
            app = desk.clean_app(self.app_probe())
        except Exception:  # noqa: BLE001 — нет Wayland: просто без приложения
            app = None
        inp = desk.input_active(self.f_desk) if self.desk_watch else None
        sleep = bool(st.get("sleep_at")) and bool(st.get("now"))
        return prefs.snapshot(t, app=app, input_active=inp, tags=(c or {}).get("tags"), sleep=sleep)

    @staticmethod
    def _track_event(track: dict | None, how: str, t: float, pos: float | None = None) -> dict | None:
        """Неявный сигнал о дорожке, которая перестала играть. how: ended (кончилась сама),
        next (music_next), play (включили другую), stop. → {kind: finish|skip, …} или None."""
        if not isinstance(track, dict) or not (track.get("id") or track.get("artist") or track.get("tags")):
            return None
        try:
            dur = float(track.get("duration"))
        except (TypeError, ValueError):
            dur = None
        if dur is not None and (not math.isfinite(dur) or dur <= 0):
            dur = None
        loop = bool(track.get("loop"))
        try:
            elapsed = max(0.0, t - float(track.get("started_at") or t))
        except (TypeError, ValueError):
            elapsed = 0.0
        if pos is not None and (not math.isfinite(pos) or pos < 0):
            pos = None
        listened = pos
        if loop and dur and elapsed >= dur:
            listened = dur
        if how == "ended" and listened is None:
            listened = elapsed
        fraction = min(1.0, listened / dur) if dur and listened is not None else None
        heard_all = fraction is not None and fraction >= 0.98
        kind = None
        if how == "ended":
            if not loop and dur:
                near_end = listened >= dur - min(FINISH_SLACK, 0.10 * dur)
                kind = "finish" if near_end else None
        elif how == "variety":
            kind = "variety"
        elif how == "next":
            kind = "finish" if heard_all else "skip"
        elif how == "play" and listened is not None:
            kind = "finish" if heard_all else "skip"
        elif how == "stop":
            kind = "finish" if heard_all else None
        if not kind:
            return None
        tags = [clean(x, 30) for x in (track.get("tags") or []) if clean(x, 30)][:5] \
            if isinstance(track.get("tags"), list) else []
        return {**{k: track[k] for k in (*RECORDING_FIELDS, *RECOMMENDATION_FIELDS, "started_at", "vein") if k in track},
                "kind": kind, "t": t, "artist": clean(track.get("artist"), 100),
                "title": clean(track.get("title"), 200), "id": track.get("id"), "tags": tags,
                "how": how, "listened_seconds": round(listened, 1) if listened is not None else None,
                "listened_fraction": round(fraction, 4) if fraction is not None else None, "duration": dur,
                "source": "radio" if track.get("radio") else track.get("source")}

    def _ipc_pos(self) -> float | None:
        try:
            return float(self.ipc("get_property", "time-pos", timeout=1.0))
        except (IpcError, TypeError, ValueError):
            return None

    def _commit_events(self, events: list) -> None:
        """Дописать неявные сигналы (дослушана, пропуск) с контекстом в taste.json. Вызывать
        без замка состояния: он берётся здесь."""
        events = [e for e in events or [] if e]
        if not events:
            return
        try:
            ctx = self.context_now() if any("ctx" not in e for e in events) else None
            with self._lock(timeout=10.0):
                d = self.load_taste()
                ev = d.get("events") if isinstance(d.get("events"), list) else []
                for e in events:
                    if e["kind"] == "variety":
                        d["rotation_break"] = {k: e[k] for k in ("artist", "seed_artist", "vein", "catalog_pool", "t")
                                               if k in e}
                    else:
                        ev.append({"ctx": ctx, **e})
                d["events"] = [x for x in ev if isinstance(x, dict)][-prefs.EVENTS_MAX:]
                write_json(self.f_taste, d)
        except (Busy, OSError) as e:
            self.log("taste", f"сигнал не записан: {e}")
            return
        for e in events:
            fraction = prefs.listened_fraction(e)
            detail = f" ({fraction:.0%}, {e['how']})" if fraction is not None else ""
            self.log(e["kind"], display(e) + detail)

    def log(self, event: str, text: str = "") -> None:
        try:
            self._dirs()
            line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {event}: {clean(text, 400)}\n"
            with open(self.f_log, "a", encoding="utf-8") as f:
                f.write(line)
            if self.f_log.stat().st_size > LOG_MAX:
                tail = self.f_log.read_bytes()[-LOG_MAX // 2:]
                tail = tail[tail.find(b"\n") + 1:]
                tmp = self.f_log.with_name(".log.tmp")
                tmp.write_bytes(tail)
                os.replace(tmp, self.f_log)
        except OSError:
            pass

    # ------------------------------------------------------------ звук вокруг
    def sink_inputs(self) -> list | None:
        rc, out, _ = self.host.run(["pactl", "-f", "json", "list", "sink-inputs"], timeout=5)
        if rc != 0:
            return None
        try:
            data = json.loads(out or "[]")
        except ValueError:
            return None
        return [x for x in data if isinstance(x, dict)] if isinstance(data, list) else None

    @staticmethod
    def _props(si: dict) -> dict:
        p = si.get("properties")
        return p if isinstance(p, dict) else {}

    def is_ours(self, si: dict) -> bool:
        return self._props(si).get("application.name") == CLIENT

    def _is_service(self, si: dict) -> bool:
        """Собственные звуки Хизер (голос, звоночек) и системные события — не «хозяин слушает»."""
        p = self._props(si)
        media = str(p.get("media.name") or "")
        app = str(p.get("application.name") or "")
        role = str(p.get("media.role") or "").lower()
        return (media.startswith("heather-") or (app == "pw-play" and "chime" in media)
                or role in ("event", "notification", "phone") or self._voice_stream(si))

    def _voice_stream(self, si: dict) -> bool:
        """1.6.0: поток озвучки Хизер по командной строке его процесса (application.process.id):
        в ней ровно аргумент --title=heather-voice. media.name может и не совпасть."""
        pid = self._stream_pid(si)
        return bool(pid) and pid != os.getpid() and self.voice_arg.encode() in proc_cmdline(pid)

    def foreign_audio(self, inputs: list) -> list[str]:
        """Чужой звук для запуска, продолжения и радио. При видимом потоке важен его уровень."""
        foreign = [si for si in inputs if not self.is_ours(si) and not self._is_service(si)]
        if not foreign:
            return self.mpris_playing()
        out = []
        for si in self._audible_inputs([si for si in foreign if self._stream_running(si)]):
            p = self._props(si)
            app = clean(p.get("application.name") or p.get("application.process.binary") or "?", 40)
            media = clean(p.get("media.name"), 80)
            out.append(f"{app}: «{media}»" if media else app)
        return out

    def _measure_playback(self, inputs: list[dict]) -> dict[int, bool]:
        return audio_levels.measure(inputs, self.host.run, safe_env())

    def _audible_inputs(self, streams: list[dict]) -> list[dict]:
        if not streams:
            return []
        measured = self.playback_probe(streams)
        # Если поток исчез или монитор недоступен, сохраняем проверку по активности потока.
        return [si for si in streams if measured.get(si.get("index")) is not False]

    def _stream_running(self, si: dict) -> bool:
        return not (si.get("corked") or si.get("mute") is True or self._silent(si))

    def mpris_playing(self) -> list[str]:
        rc, out, _ = self.host.run(["playerctl", "-a", "metadata", "--format",
                                    "{{playerName}}\t{{status}}\t{{artist}}\t{{title}}"], timeout=4)
        if rc != 0:
            return []           # playerctl нет или плееров нет
        res = []
        for line in out.splitlines():
            parts = line.split("\t")
            if len(parts) >= 2 and parts[1].strip() == "Playing":
                name = clean(parts[0], 40)
                what = clean(" — ".join(x for x in parts[2:4] if x.strip()), 80)
                res.append(f"{name}: «{what}»" if what else name)
        return res

    def preflight(self, force: bool) -> str | None:
        """Причина не включать музыку или None. force снимает только «хозяин сам слушает»."""
        if self.recording():
            return "Идёт запись экрана — музыку не включаю (в записи должна быть тишина)."
        if not force:
            talk = self.talk_refusal()
            if talk:
                return talk
        inputs = self.sink_inputs()
        if inputs is None:
            return "Не смогла проверить звук: pactl не ответил. Вслепую не включаю."
        if force:
            return None
        busy = list(dict.fromkeys(self.foreign_audio(inputs)))
        if busy:
            return ("Хозяин сам что-то слушает: " + "; ".join(busy[:4]) +
                    ". Поверх не включаю. Если он прямо попросил включить — повтори с force=true.")
        return None

    # ------------------------------------------------------------ автопауза на чужой звук (1.5.0)
    def config(self) -> dict:
        """Настройки автопаузы: DUCK_DEFAULTS, поверх — state/config.json (только известные ключи,
        числа зажаты в DUCK_LIMITS). Файл перечитывается, только если изменился."""
        raw = self._json_cached(self.f_config) or {}
        out = dict(DUCK_DEFAULTS)
        if isinstance(raw.get("duck"), bool):
            out["duck"] = raw["duck"]
        for k, (lo, hi) in DUCK_LIMITS.items():
            v = raw.get(k)
            if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v):
                out[k] = min(hi, max(lo, float(v)))
        return out

    def title_rules(self) -> tuple[radio.TitleFilter, float]:
        """1.5.1: фильтр названий для радио и плейлистов из state/config.json и предел длины для
        незнакомых исполнителей (с). Ключа radio_title_block в файле нет — один раз дописываю
        туда значения по умолчанию (прочие ключи сохраняются), чтобы хозяин видел и правил.
        Ключ есть, но не список — правила по умолчанию (в журнал). Пустой список — фильтр
        выключен: так решил хозяин."""
        raw = self._json_cached(self.f_config) or {}
        if TITLE_KEY not in raw:
            self._write_title_defaults()
        elif isinstance(raw.get(TITLE_KEY), list) and title_version(raw) < radio.TITLE_BLOCK_VERSION:
            if self._migrate_title_block():          # 1.6.2: дописать новые правила один раз
                raw = self._json_cached(self.f_config) or raw
        rules = raw.get(TITLE_KEY)
        if TITLE_KEY in raw and not isinstance(rules, list):
            self.log("config", f"{TITLE_KEY} — не список; беру правила по умолчанию")
            rules = None
        mins = raw.get(EXPLORE_MAX_KEY)
        if not (isinstance(mins, (int, float)) and not isinstance(mins, bool) and math.isfinite(mins)):
            mins = EXPLORE_MAX_DEFAULT
        lo, hi = EXPLORE_MAX_LIMITS
        return radio.TitleFilter(rules), min(hi, max(lo, float(mins))) * 60

    def _write_title_defaults(self) -> None:
        try:
            with self._lock(timeout=5.0):
                if self.f_config.exists() and read_json(self.f_config) is None:
                    return                       # файл хозяина не читается — не перезаписываю
                raw = read_json(self.f_config) or {}
                if TITLE_KEY in raw:
                    return
                raw[TITLE_KEY] = list(radio.TITLE_BLOCK_DEFAULT)
                raw[TITLE_VER_KEY] = radio.TITLE_BLOCK_VERSION
                raw.setdefault(EXPLORE_MAX_KEY, EXPLORE_MAX_DEFAULT)
                write_json(self.f_config, raw)
            self.log("config", f"дописала в config.json {TITLE_KEY} по умолчанию")
        except (Busy, OSError):
            pass

    def _migrate_title_block(self) -> bool:
        """1.6.2: дописать к списку хозяина radio_title_block правила версий новее записанной в
        radio_title_block_version (нет ключа — список 1.5.1, версия 1) и записать новую версию.
        Каждое правило дописывается один раз: что хозяин потом удалит, не вернётся. Уже стоящие
        (без учёта регистра и лишних пробелов) не дублируются, порядок и правки хозяина не
        меняются. Пустой список — фильтр выключен хозяином: только версия, правил не добавляю.
        Файл не читается или ключ не список — ничего не пишу. → записан ли файл."""
        added: list[str] = []
        try:
            with self._lock(timeout=5.0):
                if not self.f_config.exists():
                    return False
                raw = read_json(self.f_config)
                if not isinstance(raw, dict) or not isinstance(raw.get(TITLE_KEY), list):
                    return False                 # не читается или испорчен — не трогаю
                ver = title_version(raw)
                if ver >= radio.TITLE_BLOCK_VERSION:
                    return False                 # уже дописано (другим процессом)
                block = list(raw[TITLE_KEY])
                if block:
                    have = {norm_rule(r) for r in block if isinstance(r, str)}
                    for v in sorted(radio.TITLE_BLOCK_ADDED):
                        if v <= ver:
                            continue
                        for r in radio.TITLE_BLOCK_ADDED[v]:
                            if norm_rule(r) in have or len(block) >= radio.TITLE_RULES_MAX:
                                continue
                            block.append(r)
                            have.add(norm_rule(r))
                            added.append(r)
                    raw[TITLE_KEY] = block
                raw[TITLE_VER_KEY] = radio.TITLE_BLOCK_VERSION
                write_json(self.f_config, raw)
        except (Busy, OSError):
            return False
        if added:
            self.log("config", f"{TITLE_KEY}: дописала новых правил {len(added)} (версия списка "
                               f"{radio.TITLE_BLOCK_VERSION}): " + ", ".join(added))
        else:
            self.log("config", f"{TITLE_KEY}: версия списка {radio.TITLE_BLOCK_VERSION}, новых правил "
                               f"не дописывала" + (" (список пуст — фильтр выключен хозяином)"
                                                   if not raw[TITLE_KEY] else ""))
        return True

    def filter_log(self, cid: str, line: str) -> None:
        """1.6.2: кандидат отброшен фильтром — одна строка в log.txt; тот же ролик повторно не
        раньше чем через сутки (радио ищет одни и те же запросы)."""
        t = self.clock()
        last = self._filter_logged.get(cid)
        if last is not None and 0 <= t - last < FILTER_LOG_REPEAT:
            return
        if len(self._filter_logged) >= FILTER_LOG_MAX:
            for k in sorted(self._filter_logged, key=self._filter_logged.get)[:FILTER_LOG_MAX // 2]:
                del self._filter_logged[k]
        self._filter_logged[cid] = t
        self.log("radio filter", line)

    # ------------------------------------------------------------ жилы радио (1.6.3)
    def dislike_seconds(self) -> float | None:
        """Сколько «не зашло» убирает исполнителя из подбора: radio_dislike_artist в
        state/config.json — "forever" / "навсегда" (по умолчанию с 1.6.4; None — как до 1.6.3)
        или число часов ("24h", "48h", 48). Непонятное значение — сутки, как в 1.6.3."""
        raw = self._json_cached(self.f_config) or {}
        v = raw.get(DISLIKE_KEY, DISLIKE_DEFAULT)
        hours = None
        if isinstance(v, str):
            s = v.strip().casefold()
            if s in ("forever", "навсегда", "always", "permanent"):
                return None
            m = re.fullmatch(r"(\d{1,4}(?:[.,]\d+)?)\s*(?:h|ч|час|часа|часов)?", s)
            if m:
                hours = float(m.group(1).replace(",", "."))
        elif self._num_ok(v):
            hours = float(v)
        if hours is None or not hours > 0:
            hours = 24.0
        lo, hi = DISLIKE_HOURS_LIMITS
        return min(hi, max(lo, hours)) * 3600

    def compilation_keys(self) -> set[str]:
        """1.7.0: каналы, которые хозяин сам пометил подборками (radio_compilation_channels в
        state/config.json — список имён): они не становятся исполнителями, как и найденные по
        признакам (radio.compilation_artist). → ключи artist_key."""
        return self.compilation_keys_of(self._json_cached(self.f_config) or {})

    def taste_artist(self, title, artist) -> str:
        return clean(radio.taste_artist(title, clean(artist, 100), self.compilation_keys()), 100)

    def ensure_radio_defaults(self) -> None:
        """Дописать в state/config.json ключ radio_dislike_artist со значением по умолчанию, чтобы
        хозяину было видно, что его можно поменять на "forever". Ключ есть — не трогаю. Звать
        без замка состояния: он берётся здесь. Сначала — миграция 1.6.4 (один раз)."""
        self.migrate_state()
        raw = self._json_cached(self.f_config)
        if raw is not None and DISLIKE_KEY in raw:
            return
        try:
            with self._lock(timeout=5.0):
                if self.f_config.exists() and read_json(self.f_config) is None:
                    return                       # файл хозяина не читается — не перезаписываю
                raw = read_json(self.f_config) or {}
                if DISLIKE_KEY in raw:
                    return
                raw[DISLIKE_KEY] = DISLIKE_DEFAULT
                write_json(self.f_config, raw)
            self.log("config", f"дописала в config.json {DISLIKE_KEY} = {DISLIKE_DEFAULT} "
                               f"(«не зашло» убирает исполнителя из радио навсегда; на сутки — \"24h\")")
        except (Busy, OSError):
            pass

    def migrate_state(self) -> bool:
        """Preserve generic radio preferences across updates."""
        raw = self._json_cached(self.f_config)
        if raw is not None and self._migrated(raw):
            return False
        notes: list[str] = []
        try:
            with self._lock(timeout=5.0):
                if self.f_config.exists():
                    raw = read_json(self.f_config)
                    if raw is None:
                        return False             # файл хозяина не читается — не трогаю
                else:
                    raw = {}
                if self._migrated(raw):
                    return False                 # уже сделал другой процесс
                done = self._migration_done(raw)
                if done < 1:
                    raw.setdefault(DISLIKE_KEY, DISLIKE_DEFAULT)
                if done < 2:
                    # история старой версии: всё, что есть за 14 дней, — и в журнал вне state/
                    self._mirror_plays(self.load_history(), self.clock())
                    notes.append(f"история за {HISTORY_KEEP // 86400} дней продублирована в plays.json")
                if done < 3:
                    comp = self.compilation_keys_of(raw)
                    moved = self._fix_taste(lambda d: split_compilations(d, comp), ".bak-1.7.0")
                    if moved is None:
                        return False
                    notes.append(f"каналы-подборки в taste.json больше не исполнители: записей {moved}"
                                 + (" (копия до правки — taste.json.bak-1.7.0)" if moved else ""))
                if done < 5:
                    moved = self._fix_taste(fix_search_attributions, ".bak-1.11.0")
                    if moved is None:
                        return False
                    notes.append(f"исправлен исполнитель у записей вкуса: {moved}")
                raw[MIGRATION_KEY] = MIGRATION_VERSION
                write_json(self.f_config, raw)
        except (Busy, OSError) as e:
            self.log("config", f"миграция {MIGRATION_VERSION} не удалась ({type(e).__name__}); "
                               f"повторю при следующем старте")
            return False
        self.log("config", f"миграция {MIGRATION_VERSION}: " + "; ".join(notes))
        return True

    def _fix_taste(self, fn, bak_suffix: str) -> int | None:
        """Под замком: поправить taste.json функцией fn(taste) → сколько записей изменено. Перед
        записью — копия исходного файла taste.json<bak_suffix> (если её ещё нет: прерванная
        миграция исходник не перезаписывает). → число правок или None (файл испорчен)."""
        if not self.f_taste.exists():
            return 0
        original = self.f_taste.read_bytes()
        taste = read_json(self.f_taste)
        if taste is None:
            return None
        moved = fn(taste)
        if moved:
            bak = self.f_taste.with_name(self.f_taste.name + bak_suffix)
            if not bak.exists():
                tmp = bak.with_name(f".{bak.name}.{os.getpid()}.tmp")
                fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
                with os.fdopen(fd, "wb") as f:
                    f.write(original)
                os.replace(tmp, bak)             # копия до правки — сначала она
            write_json(self.f_taste, taste)
        return moved

    @staticmethod
    def compilation_keys_of(raw: dict) -> set[str]:
        v = raw.get(COMPILATION_KEY)
        if not isinstance(v, list):
            return set()
        return {k for k in (radio.artist_key(x) for x in v[:200] if isinstance(x, str)) if k}

    @staticmethod
    def _migration_done(raw: dict) -> int:
        v = raw.get(MIGRATION_KEY)
        return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else 0

    @classmethod
    def _migrated(cls, raw: dict) -> bool:
        return cls._migration_done(raw) >= MIGRATION_VERSION

    def load_veins(self) -> dict:
        """state/radio_veins.json, очищенный: закрытые жилы с истёкшим сроком, найденные
        исполнители старше двух недель и старые отметки журнала выброшены, размеры ограничены.
        Нет файла или он испорчен — пустое состояние (испорченный откладывается в .broken)."""
        d = read_json(self.f_veins) or {}
        t = self.clock()
        veins = {}
        raw = d.get("veins")
        if isinstance(raw, dict):
            for vid, v in raw.items():
                if isinstance(vid, str) and isinstance(v, dict) and self._num_ok(v.get("until")) \
                        and float(v["until"]) > t and len(vid) <= radio.VEIN_ID_MAX:
                    veins[vid] = {"until": float(v["until"]), "why": clean(v.get("why"), 200),
                                  "label": clean(v.get("label"), 60),
                                  "kind": "dislike" if v.get("kind") == "dislike" else "empty",
                                  "at": float(v["at"]) if self._num_ok(v.get("at")) else t}
        veins = dict(sorted(veins.items(), key=lambda p: -p[1]["until"])[:VEINS_MAX])
        disc = {}
        raw = d.get("discovered")
        if isinstance(raw, dict):
            for k, v in raw.items():
                if not (isinstance(k, str) and isinstance(v, dict) and self._num_ok(v.get("t"))):
                    continue
                name = clean(v.get("name"), 60)
                if not name or radio.artist_key(name) != k or t - float(v["t"]) > radio.DISCOVERED_KEEP:
                    continue
                disc[k] = {"name": name, "t": float(v["t"]), "from": clean(v.get("from"), radio.VEIN_ID_MAX)}
        disc = dict(sorted(disc.items(), key=lambda p: -p[1]["t"])[:radio.DISCOVERED_MAX])
        logged = {}
        raw = d.get("logged")
        if isinstance(raw, dict):
            logged = {k: float(v) for k, v in raw.items()
                      if isinstance(k, str) and self._num_ok(v) and 0 <= t - float(v) < VEIN_LOG_REPEAT}
        last = d.get("last")
        if isinstance(last, dict) and self._num_ok(last.get("at")):
            rec = {"at": float(last["at"]), "text": clean(last.get("text"), 240)}
            for k in ("fresh", "dupes"):         # 1.6.5: новых кандидатов и повторов в том подборе
                v = last.get(k)
                if isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 100000:
                    rec[k] = v
            last = rec
        else:
            last = None
        lq = clean(d.get("last_query"), 150) or None
        return {"version": 1, "veins": veins, "discovered": disc, "last_query": lq, "last": last,
                "logged": dict(list(logged.items())[-200:])}

    def _veins_update_locked(self, fn) -> dict:
        """Под замком состояния: прочитать radio_veins.json заново, поправить fn(d) и записать
        атомарно (write_json: временный файл и os.replace)."""
        d = self.load_veins()
        fn(d)
        self._dirs()
        write_json(self.f_veins, d)
        return d

    def _veins_update(self, fn) -> dict | None:
        try:
            with self._lock(timeout=10.0):
                return self._veins_update_locked(fn)
        except (Busy, OSError):
            return None

    def _vein_close(self, d: dict, vid: str, seconds: float, why: str, label: str, kind: str,
                    t: float) -> None:
        """Закрыть жилу до t + seconds (дольше уже стоящего срока не укорачивает)."""
        if not isinstance(vid, str) or not vid or len(vid) > radio.VEIN_ID_MAX:
            return
        old = d["veins"].get(vid)
        until = t + seconds
        if old and old["until"] > until:
            until = old["until"]
        d["veins"][vid] = {"until": until, "why": clean(why, 200), "label": clean(label, 60),
                           "kind": kind, "at": t}

    def _veins_after_pick(self, ctx: radio.Context, head: str, t: float) -> None:
        """После подбора (удачного или нет): пустые жилы — закрыть на 6 часов, найденных новых
        исполнителей — запомнить, последний запрос и строку для music_status — записать, по жилам —
        строки в log.txt (одинаковая не чаще раза в час)."""
        report = list(ctx.vein_report)
        lines: list[str] = []

        def fn(d: dict) -> None:
            for r in report:
                if r.get("state") == "empty":
                    # новый исполнитель с пустой жилой забывается, а его жила закрыта на тот срок,
                    # сколько помнятся найденные: две недели на два пустых поиска раз в 6 ч не тратим
                    new = r.get("vkind") == "new"
                    self._vein_close(d, r["vein"], radio.DISCOVERED_KEEP if new else radio.VEIN_EMPTY_SECONDS,
                                     r.get("why") or "пустая", r.get("label") or "", "empty", t)
                    if new:
                        d["discovered"].pop(str(r["vein"]).split(":", 1)[-1], None)
            for k, v in ctx.discovered.items():
                if k not in d["discovered"] and f"new:{k}"[:radio.VEIN_ID_MAX] not in d["veins"]:
                    d["discovered"][k] = {"name": v["name"], "t": t, "from": v.get("from")}
            if len(d["discovered"]) > radio.DISCOVERED_MAX:
                d["discovered"] = dict(sorted(d["discovered"].items(), key=lambda p: -p[1]["t"])
                                       [:radio.DISCOVERED_MAX])
            if ctx.last_query:
                d["last_query"] = clean(ctx.last_query, 150)
            d["last"] = {"at": t, "text": radio.veins_summary(report, head),
                         "fresh": len(ctx.fresh_ids), "dupes": len(ctx.repeat_ids)}
            words = {"found": "дала", "tried": "кандидаты не скачались или не подошли",
                     "empty": f"пустая, закрыта на {radio.VEIN_EMPTY_SECONDS // 3600} ч",
                     "error": "поиск не ответил", "stopped": "подбор прерван, жила не дослушана"}
            for r in report:
                key = f"{r['vein']}|{r.get('state')}"
                if key in d["logged"]:
                    continue
                d["logged"][key] = t
                qs = ", ".join(f"«{clean(q, 60)}»" for q in r.get("queries") or [])
                word = words.get(r.get("state"), "?")
                if r.get("state") == "empty" and r.get("vkind") == "new":
                    word = f"пустая, исполнитель забыт, жила закрыта на {radio.DISCOVERED_KEEP // 86400} дн"
                lines.append(f"{radio.vein_label(r)} [{clean(r['vein'], 80)}] — {word}: "
                             f"{clean(r.get('why'), 160)}; запросы: {qs}")

        if self._veins_update(fn) is None:
            return
        for ln in lines:
            self.log("radio vein", ln)

    @staticmethod
    def _silent(si: dict) -> bool:
        """Громкость потока на нуле во всех каналах (pactl: volume.<канал>.value)."""
        vol = si.get("volume")
        if not isinstance(vol, dict) or not vol:
            return False
        vals = [c.get("value") for c in vol.values() if isinstance(c, dict)]
        return bool(vals) and all(isinstance(v, (int, float)) and v <= 0 for v in vals)

    def duck_sources(self, inputs: list, own_pid: int | None = None) -> list[str]:
        """Чужие потоки, которые сейчас звучат: не наш mpv (по application.name и по
        application.process.id), не на паузе (corked), не заглушённые и не на нулевой громкости,
        не голос и звоночек Хизер, не системные события и уведомления. → имена приложений (без
        названий медиа: они в состояние и журнал не попадают). Два потока одного приложения —
        одно имя."""
        candidates = []
        for si in inputs:
            if self.is_ours(si) or not self._stream_running(si):
                continue
            p = self._props(si)
            try:
                if own_pid and int(p.get("application.process.id")) == own_pid:
                    continue
            except (TypeError, ValueError):
                pass
            media = str(p.get("media.name") or "")
            app = str(p.get("application.name") or "")
            role = str(p.get("media.role") or "").lower()
            if media.startswith("heather-") or (app == "pw-play" and "chime" in media) \
                    or role in DUCK_IGNORED_ROLES or self._voice_stream(si):
                continue
            candidates.append(si)
        return list(dict.fromkeys(clean(self._props(si).get("application.name")
                                        or self._props(si).get("application.process.binary") or "?", 40)
                                  for si in self._audible_inputs(candidates)))

    def _now_alive(self, st: dict) -> bool:
        """Дёшево (одно чтение /proc): жив ли mpv текущей дорожки с нашим сокетом. pid неизвестен
        или не совпал — полный поиск по /proc."""
        now = st.get("now")
        if not now:
            return False
        pid = now.get("pid")
        if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
            try:
                cmd = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
            except OSError:
                cmd = []
            if f"--input-ipc-server={self.sock}".encode() in cmd and \
                    proc_state(pid) not in ("", "Z", "X", "x"):
                return True
        return self.alive()

    def _fade(self, start: float, end: float, seconds: float) -> None:
        """Плавно сменить громкость mpv (шаг FADE_STEP). IpcError — наружу."""
        steps = max(1, int(round(seconds / FADE_STEP))) if seconds > 0 else 1
        for i in range(1, steps + 1):
            self.ipc("set_property", "volume", round(start + (end - start) * i / steps, 1), timeout=1.0)
            if seconds > 0:
                time.sleep(seconds / steps)

    def _duck_reset(self) -> None:
        self._duck["foreign"] = self._duck["quiet"] = None

    def duck_step(self) -> str | None:
        """Шаг сторожа по звуку (раз в duck_poll_s), см. sound_step. → только события автопаузы на
        чужой звук, как в 1.5.0: "pause", "resume" или None."""
        return next((e for e in self.sound_step() if e in ("pause", "resume")), None)

    def sound_step(self) -> list[str]:
        """Шаг сторожа по звуку (раз в duck_poll_s), по порядку важности:
        1) режим «голос↔голос» (1.6.0) — пауза voice и продолжение после разговора;
        2) голос Хизер (1.6.0), только пока музыка играет — приглушение и возврат громкости;
        3) автопауза на чужой звук (1.5.0): чужой поток звучит непрерывно duck_threshold_s —
           плавная автопауза; на автопаузе чужого звука нет непрерывно duck_resume_s — плавное
           продолжение. Ручная пауза, пауза записи экрана и выключенная автопауза — pactl не
           зовётся. → список событий шага: voice_pause, voice_resume, voice_to_auto, duck, unduck,
           pause, resume."""
        st = self.load()
        if not st["now"] or not self._now_alive(st):
            self._duck_reset()           # mpv нет — флаг снимет шаг сторожа (tick)
            self._voice_reset()
            return []
        m = self.mono()
        ev = self._talk_step(st, m)
        if ev:
            return [ev]                  # состояние поменялось — остальное на следующем шаге
        out = []
        auto = st["paused_by"] == "auto"
        playing = False
        if st["paused_by"] is None:
            try:
                playing = not self.ipc("get_property", "pause", timeout=0.5)
            except IpcError:
                return out
        if playing:
            ev = self._voice_duck_step(st, m)
            if ev:
                out.append(ev)
        else:
            self._voice_reset()          # на паузе голос не отслеживаю: продолжение решит само
        ev = self._autopause_step(st, auto, playing, m)
        if ev:
            out.append(ev)
        return out

    def _autopause_step(self, st: dict, auto: bool, playing: bool, m: float) -> str | None:
        """Детектор чужого звука (1.5.0, без изменений по смыслу). → "pause", "resume" или None."""
        cfg = self.config()
        if not auto and (not cfg["duck"] or not playing):
            self._duck_reset()           # выключено, пауза (ручная, запись) — чужой звук не важен
            return None
        inputs = self.sink_inputs()
        if inputs is None:
            return None                  # pactl не ответил — ничего не решаю, отсчёты не трогаю
        pid = st["now"].get("pid")
        active = self.duck_sources(inputs, pid if isinstance(pid, int) else None)
        d = self._duck
        if active:
            d["quiet"] = None
            if d["foreign"] is None:
                d["foreign"] = m
        else:
            d["foreign"] = None
            if d["quiet"] is None:
                d["quiet"] = m
        if st["duck_hold"]:
            # музыку включили поверх его звука по прямой просьбе: ждём, пока его звук стихнет
            if not active:
                self._duck_release_hold()
            return None
        if not auto:
            if active and m - d["foreign"] >= cfg["duck_threshold_s"]:
                return self._duck_pause(active, cfg)
            return None
        if not active and m - d["quiet"] >= cfg["duck_resume_s"]:
            return self._duck_resume(cfg)
        return None

    def _duck_release_hold(self) -> None:
        try:
            with self._lock(timeout=1.0):
                st = self.load()
                if st["duck_hold"]:
                    st["duck_hold"] = False
                    self.save(st)
        except Busy:
            pass

    def _duck_pause(self, active: list[str], cfg: dict) -> str | None:
        """Под замком, всё проверив заново: затухание за duck_fade_out_s, пауза, громкость mpv
        обратно (на паузе её не слышно; ручное продолжение пойдёт с прежней громкостью),
        paused_by="auto" с причиной и временем."""
        t = self.clock()
        reason = "у хозяина зазвучало своё: " + ", ".join(active[:3])
        try:
            with self._lock(timeout=2.0):
                st = self.load()
                now = st["now"]
                if not now or st["paused_by"] or st["duck_hold"] or not self.config()["duck"] \
                        or not self._now_alive(st) or self.recording():
                    return None
                try:
                    if self.ipc("get_property", "pause", timeout=1.0):
                        return None
                    vol0 = float(self.ipc("get_property", "volume", timeout=1.0))
                except (IpcError, TypeError, ValueError):
                    return None
                # 1.6.1: флаг — до самого действия (player.json и метка вне state/): оборвись сторож
                # посреди затухания или замени установка player.json — пауза останется автопаузой
                st.update(paused_by="auto", auto_paused={"reason": reason, "at": t,
                                                         "track": now.get("started_at")})
                self.save(st)
                if not self._fade_pause(vol0, cfg["duck_fade_out_s"], "auto pause"):
                    st.update(paused_by=None, auto_paused=None)
                    self.save(st)
                    return None
                self._publish_locked(st)
        except Busy:
            return None
        self._duck_reset()
        self.log("auto pause", reason)
        return "pause"

    def _duck_resume(self, cfg: dict) -> str | None:
        """Под замком, всё проверив заново: автопауза ещё стоит, та же дорожка, нет записи экрана,
        mpv на паузе. Громкость 0 → продолжить → нарастание до заданной за duck_fade_in_s."""
        try:
            with self._lock(timeout=2.0):
                st = self.load()
                now, ap = st["now"], st["auto_paused"]
                if st["paused_by"] != "auto" or not now or not ap or not self._now_alive(st):
                    return None
                if ap.get("track") != now.get("started_at"):
                    # другая дорожка (так не бывает: новый запуск снимает автопаузу) — не продолжаю
                    st.update(paused_by="heather", auto_paused=None)
                    self.save(st)
                    self._publish_locked(st)
                    return None
                if self.recording():
                    return None          # продолжу после записи экрана, если будет тихо
                if not st["voice_hold"] and self.talk_active(st):
                    return None          # 1.6.0: начался голосовой разговор — шаг разговора поставит его паузу
                try:
                    paused = bool(self.ipc("get_property", "pause", timeout=1.0))
                except IpcError:
                    return None
                if not paused:           # уже играет — значит, продолжили без нас
                    st.update(paused_by=None, auto_paused=None)
                    self.save(st)
                    self._publish_locked(st)
                    return None
                # 1.6.0: с учётом приглушения — если Хизер как раз говорит, нарастание до ×уровень
                target = round(float(st["volume"]) * self._resume_gain(st), 1)
                if not self._fade_resume(target, cfg["duck_fade_in_s"], "auto resume"):
                    return None
                st.update(paused_by=None, auto_paused=None)
                self.save(st)
                self._publish_locked(st)
        except Busy:
            return None
        self._duck_reset()
        self.log("auto resume", "чужой звук стих")
        return "resume"

    def duck(self, mode=None) -> tuple[bool, str]:
        """music_duck(on|off|status): включить, выключить автопаузу на чужой звук или показать."""
        m = "status" if mode is None else mode
        if isinstance(m, str):
            v = m.strip().lower()
            m = True if v in ("on", "true", "1", "вкл", "да") else False if v in ("off", "false", "0", "выкл", "нет") \
                else "status" if v in ("status", "", "статус") else None
        if m is None:
            return False, "mode — on (включить автопаузу), off (выключить) или status."
        if isinstance(m, bool):
            try:
                with self._lock():
                    raw = read_json(self.f_config) or {}
                    out = {k: v for k, v in raw.items() if k not in DUCK_DEFAULTS}   # чужие ключи не теряем
                    out.update(self.config())
                    out["duck"] = m
                    write_json(self.f_config, out)
                    st = self.load()
                    self._publish_locked(st)
            except (Busy, OSError) as e:
                return False, f"Не получилось сохранить настройку: {clean(e, 120)}"
            self.log("duck", "включена" if m else "выключена")
            if m:
                if st["now"] and self.alive():
                    self.ensure_watcher()
                return True, ("Автопауза включена: когда у хозяина зазвучит своё дольше "
                              f"{self._num(self.config()['duck_threshold_s'])} с, плавно поставлю музыку "
                              "на паузу и продолжу сама, когда его звук стихнет.")
            text = "Автопауза выключена: на чужой звук музыка больше не реагирует."
            if st["paused_by"] == "auto":
                text += (" Музыка сейчас на автопаузе — она снимется сама, когда его звук стихнет "
                         "(или продолжи music_resume, останови music_stop).")
            return True, text
        self.ensure_voice_defaults()
        st = self.load()
        return True, "\n".join(self._duck_lines(st, with_streams=True) + self._voice_lines(st))

    @staticmethod
    def _num(x: float) -> str:
        return f"{x:g}".replace(".", ",")

    def _duck_lines(self, st: dict, with_streams: bool = False) -> list[str]:
        cfg = self.config()
        n = self._num
        lines = [f"Автопауза на чужой звук: {'включена' if cfg['duck'] else 'выключена'} (порог "
                 f"{n(cfg['duck_threshold_s'])} с, продолжаю после {n(cfg['duck_resume_s'])} с тишины, "
                 f"затухание {n(cfg['duck_fade_out_s'])} с, нарастание {n(cfg['duck_fade_in_s'])} с; "
                 f"автопауза дольше {n(cfg['duck_max_pause_h'])} ч — остановка)."]
        ap = st["auto_paused"]
        if st["paused_by"] == "auto" and ap:
            lines.append(f"Сейчас автопауза с {hhmm(ap['at'])}: {ap['reason'] or 'чужой звук'}. Продолжу "
                         f"сама, когда его звук стихнет; остановлю в "
                         f"{hhmm(ap['at'] + cfg['duck_max_pause_h'] * 3600)}, если он не стихнет.")
        elif st["duck_hold"]:
            lines.append("Музыку включили поверх его звука (force) — пока он не стихнет, автопаузы нет.")
        if with_streams:
            inputs = self.sink_inputs()
            if inputs is None:
                lines.append("Потоки PipeWire проверить не вышло: pactl не ответил.")
            else:
                pid = (st["now"] or {}).get("pid")
                src = self.duck_sources(inputs, pid if isinstance(pid, int) else None)
                lines.append("Чужой звук сейчас: " + (", ".join(src) if src else "нет") + ".")
        return lines

    # ------------------------------------------------------------ голос Хизер (1.6.0)
    def voice_config(self) -> dict:
        """Настройки голоса: VOICE_DEFAULTS, поверх — state/config.json (только известные ключи,
        числа зажаты в VOICE_LIMITS). Отдельно от config(): автопауза читает свои ключи как в 1.5.x."""
        raw = self._json_cached(self.f_config) or {}
        out = dict(VOICE_DEFAULTS)
        for k in ("voice_duck", "talk_pause"):
            if isinstance(raw.get(k), bool):
                out[k] = raw[k]
        for k, (lo, hi) in VOICE_LIMITS.items():
            v = raw.get(k)
            if self._num_ok(v):
                out[k] = min(hi, max(lo, float(v)))
        return out

    def ensure_voice_defaults(self) -> None:
        """Дописать в state/config.json недостающие ключи голоса со значениями по умолчанию, чтобы
        хозяину было что править. Ключ уже есть — не трогаю (что бы там ни было). Звать без
        замка состояния: он берётся здесь."""
        raw = self._json_cached(self.f_config)
        if raw is not None and all(k in raw for k in VOICE_DEFAULTS):
            return
        try:
            with self._lock(timeout=5.0):
                if self.f_config.exists() and read_json(self.f_config) is None:
                    return                       # файл хозяина не читается — не перезаписываю
                raw = read_json(self.f_config) or {}
                missing = [k for k in VOICE_DEFAULTS if k not in raw]
                if not missing:
                    return
                for k in missing:
                    raw[k] = VOICE_DEFAULTS[k]
                write_json(self.f_config, raw)
            self.log("config", "дописала в config.json настройки голоса: " + ", ".join(missing))
        except (Busy, OSError):
            pass

    def voice_pids(self) -> list[int]:
        """Живые процессы озвучки Хизер: в командной строке ровно аргумент voice_arg
        (--title=heather-voice). Один проход по /proc, несколько миллисекунд; зомби не считаются."""
        needle = self.voice_arg.encode()
        out, me = [], os.getpid()
        try:
            entries = os.listdir("/proc")
        except OSError:
            return out
        for e in entries:
            if not e.isdigit() or int(e) == me:
                continue
            try:
                cmd = Path("/proc", e, "cmdline").read_bytes()
            except OSError:
                continue
            if needle in cmd and needle in cmd.split(b"\0") and proc_state(int(e)) not in ("", "Z", "X", "x"):
                out.append(int(e))
        return out

    def _mode_file_read(self) -> dict:
        """Файл режима приложения: {"problem": missing|unreadable} или {mode, updated_at, src,
        mtime}. Только чтение: файл не создаётся, не правится и не переименовывается (он
        приложения), по ссылкам не идём. Файл крошечный — читается целиком каждый раз."""
        try:
            fd = os.open(self.mode_file, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
        except FileNotFoundError:
            return {"problem": "missing"}
        except OSError:
            return {"problem": "unreadable"}
        try:
            s = os.fstat(fd)
            if not stat.S_ISREG(s.st_mode) or s.st_size > MODE_MAX_BYTES:
                return {"problem": "unreadable"}
            raw = b""
            while len(raw) <= MODE_MAX_BYTES:
                chunk = os.read(fd, MODE_MAX_BYTES + 1 - len(raw))
                if not chunk:
                    break
                raw += chunk
        except OSError:
            return {"problem": "unreadable"}
        finally:
            os.close(fd)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            data = None
        if not isinstance(data, dict) or len(raw) > MODE_MAX_BYTES:
            return {"problem": "unreadable"}
        mode = data.get("mode")
        up = data.get("updated_at")
        src = data.get("voice_src")
        return {"mode": mode.strip().lower() if isinstance(mode, str) else None,
                "updated_at": float(up) if self._num_ok(up) else None,
                "src": src if src in ("pc", "phone") else None,
                # 1.6.1: voice_src как есть (для music_status; в логике не участвует)
                "src_raw": None if src is None else clean(src if isinstance(src, str) else json.dumps(src), 20),
                "mtime": s.st_mtime}

    def voice_mode(self, st: dict | None = None, gate: float | None = None) -> dict:
        """Режим «голос↔голос» сейчас → {talk, source: "manual"|"file"|None, mode, name, src,
        problem, manual_at}. talk — только True/False: «неизвестно» (файла нет, он не читается,
        старше суток, режим незнакомый) — это не разговор, и problem говорит почему. Ручной флаг
        (music_voice_mode on) главнее файла и живёт не дольше суток. gate — часы сторожа: тогда
        файл читается не чаще раза в MODE_EVERY."""
        st = self.load() if st is None else st
        t = self.clock()
        if gate is not None and self._mode_seen is not None and gate < self._mode_next:
            f = self._mode_seen
        else:
            f = self._mode_file_read()
            if gate is not None:
                self._mode_seen, self._mode_next = f, gate + MODE_EVERY
        mode, problem, unknown = f.get("mode"), None, None
        if f.get("problem") == "missing":
            problem = "файл режима не найден"
        elif f.get("problem"):
            problem = "файл режима не читается (нужен JSON-объект до 64 КБ)"
        else:
            fresh = f["mtime"]
            if f["updated_at"] is not None and f["updated_at"] <= t + 300:
                fresh = max(fresh, f["updated_at"])       # время из будущего не считается
            if t - fresh > MODE_STALE:
                problem = (f"файл режима не обновлялся больше суток (с "
                           f"{time.strftime('%d.%m %H:%M', time.localtime(fresh))})")
            elif not mode:
                problem = "в файле режима нет поля mode"
            elif mode not in TALK_MODES and mode not in QUIET_MODES:
                # 1.6.1: новый режим приложения, которого модуль не знает, — обычный (не голосовой);
                # в журнал — один раз, с самим ключом
                unknown = clean(mode, 40)
                self._warn_mode(unknown)
        out = {"talk": False, "source": None, "mode": None, "name": None, "src": None,
               "src_raw": None, "unknown": None, "problem": problem, "manual_at": None}
        if problem is None:
            out.update(talk=mode in TALK_MODES, source="file", mode=unknown or mode, src=f.get("src"),
                       src_raw=f.get("src_raw"), unknown=unknown,
                       name=TALK_MODES.get(mode) or QUIET_MODES.get(mode) or unknown)
        man = st["voice_manual"]
        if man and t - man["at"] < MODE_STALE:
            if not out["talk"]:
                out.update(mode="talk", name="голосовой разговор", src=None)
            out.update(talk=True, source="manual", manual_at=man["at"])
        return out

    def _warn_mode(self, key: str) -> None:
        """Незнакомый режим из файла приложения — одна строка в журнал на каждый ключ: помню в
        процессе и в state/mode-warned.json (сторож читает режим раз в секунду, инструменты —
        каждый в своём процессе). Сбой записи — не беда: в худшем случае строка повторится."""
        if not key or key in self._mode_warned:
            return
        d = read_json(self.f_mode_warned) or {}
        keys = [k for k in d.get("keys") or [] if isinstance(k, str)] if isinstance(d.get("keys"), list) else []
        self._mode_warned.update(keys)
        if key in self._mode_warned:
            return
        self._mode_warned.add(key)
        self.log("voice mode", f"незнакомый режим в файле режима: «{key}» — считаю обычным (не голосовым)")
        try:
            self._dirs()
            write_json(self.f_mode_warned, {"keys": (keys + [key])[-MODE_WARNED_MAX:]})
        except OSError:
            pass

    @staticmethod
    def _src_words(mi: dict) -> str:
        """voice_src из файла режима для показа: pc / phone / не указан (1.6.1: только показ)."""
        raw = mi.get("src_raw")
        if raw is None:
            return "voice_src: не указан"
        return "voice_src: " + {"pc": "pc (компьютер)", "phone": "phone (телефон)"}.get(
            raw, f"«{raw}» (незнакомое значение)")

    @staticmethod
    def _mode_words(mi: dict) -> str:
        if mi["source"] == "manual":
            return "режим включён вручную, music_voice_mode"
        src = {"phone": ", с телефона", "pc": ", на компьютере"}.get(mi["src"] or "", "")
        return f"режим «{mi['name'] or mi['mode']}»{src}"

    def talk_active(self, st: dict | None = None) -> bool:
        """Идёт голосовой разговор и пауза на него включена (talk_pause)."""
        return self.voice_config()["talk_pause"] and self.voice_mode(st)["talk"]

    def talk_refusal(self) -> str | None:
        """Причина не включать музыку без force: идёт голосовой разговор. Иначе None."""
        if not self.voice_config()["talk_pause"]:
            return None
        mi = self.voice_mode()
        if not mi["talk"]:
            return None
        return (f"Идёт голосовой разговор ({self._mode_words(mi)}) — музыку не включаю: на это время "
                f"она на паузе. Если хозяин прямо попросил — повтори с force=true.")

    def _eff_volume(self, st: dict) -> float:
        """Громкость для mpv: выбранная × множитель приглушения на голос, если оно сейчас есть.
        Сохранённая громкость (player.json volume) от приглушения не меняется."""
        g = self.voice_config()["voice_duck_level"] if st["voice_ducked"] else 1.0
        return round(float(st["volume"]) * g, 1)

    def _voice_reset(self) -> None:
        self._voice["seen"] = self._voice["gone"] = None

    def _gain_now(self, st: dict) -> float:
        """Множитель громкости, который сторож применил последним; сторож только начал — как
        записано в player.json."""
        if self._vgain is None:
            self._vgain = self.voice_config()["voice_duck_level"] if st["voice_ducked"] else 1.0
        return self._vgain

    def _voice_duck_step(self, st: dict, m: float) -> str | None:
        """Музыка играет: следить за голосом Хизер. Голос звучит непрерывно voice_duck_threshold_s —
        приглушить; его нет непрерывно voice_duck_hold_s (или приглушение выключили) — вернуть
        громкость. → "duck", "unduck" или None."""
        vc = self.voice_config()
        if not vc["voice_duck"] and not st["voice_ducked"]:
            self._voice_reset()
            return None
        present = bool(self.voice_pids())
        v = self._voice
        if present:
            v["gone"] = None
            if v["seen"] is None:
                v["seen"] = m
        else:
            v["seen"] = None
            if v["gone"] is None:
                v["gone"] = m
        if not st["voice_ducked"]:
            if vc["voice_duck"] and present and m - v["seen"] >= vc["voice_duck_threshold_s"]:
                return self._voice_duck_set(True, vc, m)
            return None
        if not vc["voice_duck"] or (not present and m - v["gone"] >= vc["voice_duck_hold_s"]):
            return self._voice_duck_set(False, vc, m)
        if self._vramp is None and abs(self._gain_now(st) - vc["voice_duck_level"]) > 1e-3:
            # хозяин поменял уровень в config.json, пока она говорит — плавно к новому
            self._vramp = {"from": self._gain_now(st), "to": vc["voice_duck_level"], "t0": m,
                           "dur": vc["voice_duck_fade_out_s"]}
            self.ramp_step()
        return None

    def _voice_duck_set(self, on: bool, vc: dict, m: float) -> str | None:
        """Записать приглушение в player.json (его видят music_volume, music_resume и запуск
        дорожки) и начать плавное изменение множителя."""
        try:
            with self._lock(timeout=1.0):
                st = self.load()
                if not st["now"] or st["paused_by"]:
                    return None
                g0 = self._gain_now(st)
                st["voice_ducked"] = on
                self.save(st)
                self._publish_locked(st)
        except Busy:
            return None                  # попробую на следующем шаге
        g1 = vc["voice_duck_level"] if on else 1.0
        self._vramp = {"from": g0, "to": g1, "t0": m,
                       "dur": vc["voice_duck_fade_out_s"] if on else vc["voice_duck_fade_in_s"]}
        self.log("voice duck", f"её голос — музыка тише (×{self._num(g1)})" if on else
                 "её голос стих — громкость как была")
        self.ramp_step()
        return "duck" if on else "unduck"

    def ramp_step(self) -> bool:
        """Сторож: шаг плавного приглушения (раз в FADE_STEP, пока оно идёт). Громкость mpv =
        выбранная громкость из player.json (читается каждый шаг — ручное изменение учитывается) ×
        множитель. Под замком: music_volume не перебьёт шаг устаревшим значением. На паузе mpv не
        трогается — продолжение само выставит громкость. → идёт ли изменение дальше."""
        r = self._vramp
        if not r:
            return False
        m = self.mono()
        frac = 1.0 if r["dur"] <= 0 else max(0.0, min(1.0, (m - r["t0"]) / r["dur"]))
        g = r["from"] + (r["to"] - r["from"]) * frac
        try:
            with self._lock(timeout=0.2):
                st = self.load()
                if st["now"] and not st["paused_by"]:
                    try:
                        self.ipc("set_property", "volume", round(float(st["volume"]) * g, 1), timeout=0.5)
                    except IpcError:
                        pass
        except Busy:
            return True                  # шаг пропущен — следующий догонит по часам
        self._vgain = g
        if frac >= 1.0:
            self._vramp = None
        return self._vramp is not None

    def _resume_gain(self, st: dict) -> float:
        """Под замком, перед продолжением после авто- или голосовой паузы: приглушение — по тому,
        говорит ли Хизер прямо сейчас (пока музыка стояла, голос не отслеживался). Меняет st
        (voice_ducked) — сохранит вызвавший. → множитель."""
        vc = self.voice_config()
        on = vc["voice_duck"] and bool(self.voice_pids())
        st["voice_ducked"] = on
        self._vramp = None
        self._vgain = vc["voice_duck_level"] if on else 1.0
        self._voice_reset()
        return self._vgain

    def _fade_pause(self, vol0: float, seconds: float, what: str) -> bool:
        """Под замком: затухание vol0 → 0, пауза, громкость обратно vol0 (на паузе её не слышно, а
        ручное продолжение пойдёт как было). Сбой — громкость обратно, False."""
        try:
            self._fade(vol0, 0.0, seconds)
            self.ipc("set_property", "pause", True, timeout=1.0)
        except IpcError as e:
            try:
                self.ipc("set_property", "volume", vol0, timeout=1.0)
            except IpcError:
                pass
            self.log(f"{what} failed", str(e))
            return False
        try:
            self.ipc("set_property", "volume", vol0, timeout=1.0)
        except IpcError:
            pass
        return True

    def _fade_resume(self, target: float, seconds: float, what: str) -> bool:
        """Под замком: громкость 0 → снять паузу → нарастание до target. False — паузу снять не
        вышло (флаги не трогать)."""
        try:
            if seconds > 0:
                self.ipc("set_property", "volume", 0, timeout=1.0)
            self.ipc("set_property", "pause", False, timeout=1.0)
        except IpcError as e:
            self.log(f"{what} failed", str(e))
            return False
        try:
            self._fade(0.0, float(target), seconds)
        except IpcError:
            try:
                self.ipc("set_property", "volume", target, timeout=1.0)
            except IpcError:
                pass
        return True

    def _set_voice_hold(self, on: bool) -> None:
        try:
            with self._lock(timeout=1.0):
                st = self.load()
                if st["voice_hold"] != on:
                    st["voice_hold"] = on
                    self.save(st)
        except Busy:
            pass

    def _talk_step(self, st: dict, m: float) -> str | None:
        """Шаг сторожа: режим «голос↔голос». Начался — плавная пауза voice (автопауза на чужой
        звук становится паузой на разговор: он главнее); кончился (или режим неизвестен, или
        talk_pause выключили) — плавное продолжение. Ручная пауза и пауза записи экрана не
        трогаются. → "voice_pause", "voice_resume", "voice_to_auto" или None."""
        talk = self.voice_config()["talk_pause"] and self.voice_mode(st, gate=m)["talk"]
        pb = st["paused_by"]
        if not talk:
            if st["voice_hold"]:
                self._set_voice_hold(False)      # разговор кончился — следующий снова поставит паузу
            return self._voice_resume() if pb == "voice" else None
        if st["voice_hold"] or pb not in (None, "auto"):
            return None
        return self._voice_pause()

    def _voice_pause(self) -> str | None:
        """Под замком, всё проверив заново: затухание за talk_pause_fade_out_s, пауза,
        paused_by="voice". На автопаузе — без затухания (музыка уже стоит), отсчёт трёх часов
        идёт с начала автопаузы."""
        t = self.clock()
        vc = self.voice_config()
        try:
            with self._lock(timeout=2.0):
                st = self.load()
                now = st["now"]
                mi = self.voice_mode(st)
                if not now or st["voice_hold"] or not (vc["talk_pause"] and mi["talk"]) \
                        or not self._now_alive(st):
                    return None
                since = t
                fade = None
                if st["paused_by"] == "auto" and st["auto_paused"]:
                    since = min(t, st["auto_paused"]["at"])
                elif st["paused_by"]:
                    return None
                else:
                    try:
                        if self.ipc("get_property", "pause", timeout=1.0):
                            return None          # mpv на паузе, а мы о ней не знаем — не трогаю
                        fade = float(self.ipc("get_property", "volume", timeout=1.0))
                    except (IpcError, TypeError, ValueError):
                        return None
                # 1.6.1: флаг — до самого действия (см. _duck_pause)
                st.update(paused_by="voice", voice_paused=True, auto_paused=None,
                          voice_pause={"at": since, "track": now.get("started_at"), "mode": mi["mode"],
                                       "src": mi["src"], "source": mi["source"]})
                self.save(st)
                if fade is not None and not self._fade_pause(fade, vc["talk_pause_fade_out_s"], "voice pause"):
                    st.update(paused_by=None, voice_paused=False, voice_pause=None)
                    self.save(st)
                    return None
                self._publish_locked(st)
        except Busy:
            return None
        self._duck_reset()
        self._voice_reset()
        self.log("voice pause", self._mode_words(mi))
        return "voice_pause"

    def _voice_resume(self) -> str | None:
        """Под замком, всё проверив заново: пауза на разговор ещё стоит, та же дорожка, нет записи
        экрана, mpv на паузе. Если у хозяина играет своё (и автопауза включена) — пауза
        становится автопаузой и снимется, когда его звук стихнет. Иначе громкость 0 → продолжить →
        нарастание за talk_pause_fade_in_s до выбранной громкости (с приглушением, если Хизер
        как раз говорит)."""
        vc = self.voice_config()
        try:
            with self._lock(timeout=2.0):
                st = self.load()
                now, vp = st["now"], st["voice_pause"]
                if st["paused_by"] != "voice" or not now or not vp or not self._now_alive(st):
                    return None
                if vp.get("track") != now.get("started_at"):
                    st.update(paused_by="heather", voice_paused=False, voice_pause=None)
                    self.save(st)
                    self._publish_locked(st)
                    return None
                if self.recording():
                    return None          # продолжу после записи экрана
                try:
                    paused = bool(self.ipc("get_property", "pause", timeout=1.0))
                except IpcError:
                    return None
                if not paused:           # уже играет — продолжили без нас
                    st.update(paused_by=None, voice_paused=False, voice_pause=None)
                    self.save(st)
                    self._publish_locked(st)
                    return None
                if self.config()["duck"]:
                    inputs = self.sink_inputs()
                    if inputs is None:
                        return None      # pactl не ответил — ничего не решаю
                    pid = now.get("pid")
                    active = self.duck_sources(inputs, pid if isinstance(pid, int) else None)
                    if active:
                        st.update(paused_by="auto", voice_paused=False, voice_pause=None, auto_paused={
                            "reason": "после голосового разговора у хозяина играет своё: " + ", ".join(active[:3]),
                            "at": vp["at"], "track": now.get("started_at")})
                        self.save(st)
                        self._publish_locked(st)
                        self._duck_reset()
                        self.log("auto pause", "голосовой разговор кончился, у хозяина играет своё")
                        return "voice_to_auto"
                target = round(float(st["volume"]) * self._resume_gain(st), 1)
                if not self._fade_resume(target, vc["talk_pause_fade_in_s"], "voice resume"):
                    return None
                st.update(paused_by=None, voice_paused=False, voice_pause=None)
                self.save(st)
                self._publish_locked(st)
        except Busy:
            return None
        self._duck_reset()
        self.log("voice resume", "голосовой разговор кончился")
        return "voice_resume"

    def voice_mode_tool(self, mode=None) -> tuple[bool, str]:
        """music_voice_mode(on|off|status): режим «голос↔голос» вручную — запасной путь, пока
        приложение не пишет файл режима, и для проверки."""
        m = self._onoff(mode)
        if m is None:
            return False, "mode — on (считать, что идёт голосовой разговор), off (снять) или status."
        self.ensure_voice_defaults()
        if isinstance(m, bool):
            t = self.clock()
            try:
                with self._lock():
                    st = self.load()
                    had = st["voice_manual"] is not None
                    st["voice_manual"] = {"at": t} if m else None
                    self.save(st)
                    self._publish_locked(st)
            except (Busy, OSError) as e:
                return False, f"Не получилось сохранить: {clean(e, 120)}"
            self.log("voice mode", "вручную: включён" if m else "вручную: снят")
            mi = self.voice_mode(st)
            vc = self.voice_config()
            playing = bool(st["now"]) and self.alive()
            if m:
                text = (f"Считаю, что идёт голосовой разговор (вручную, до music_voice_mode off, но не "
                        f"дольше суток — до {hhmm(t + MODE_STALE)} завтра).")
                if not vc["talk_pause"]:
                    text += " Но пауза на разговор выключена (talk_pause=false) — музыка играет как есть."
                elif playing:
                    text += (" Музыку за секунду-две плавно поставлю на паузу и продолжу, когда режим "
                             "снимешь. music_play без force пока отказывает.")
                    self.ensure_watcher()
                else:
                    text += " Сейчас ничего не играет; music_play без force пока отказывает."
                return True, text
            text = ("Ручной режим снят." if had else "Ручного режима и не было.") + " " + \
                self._mode_line(mi) + "."
            if st["paused_by"] == "voice" and not mi["talk"]:
                text += " Музыка на паузе из-за разговора — за секунду-две плавно продолжу."
                self.ensure_watcher()
            return True, text
        return True, "\n".join(self._voice_lines(self.load()))

    @staticmethod
    def _onoff(mode):
        """on|off|status → True|False|"status"; не разобрали — None."""
        m = "status" if mode is None else mode
        if isinstance(m, str):
            v = m.strip().lower()
            m = True if v in ("on", "true", "1", "вкл", "да") else False if v in ("off", "false", "0", "выкл", "нет") \
                else "status" if v in ("status", "", "статус") else None
        return m

    def duck_voice(self, mode=None, part=None) -> tuple[bool, str]:
        """music_duck_voice(on|off|status, part=duck|talk): включить или выключить приглушение на
        голос Хизер (duck) или паузу на голосовой разговор (talk). Остальные ключи config.json не
        трогаются."""
        m = self._onoff(mode)
        p = str(part or "duck").strip().lower()
        key = {"duck": "voice_duck", "voice": "voice_duck", "talk": "talk_pause"}.get(p)
        if m is None or key is None:
            return False, "mode — on, off или status; part — duck (приглушение на её голос) или talk (пауза на разговор)."
        self.ensure_voice_defaults()
        if isinstance(m, bool):
            try:
                with self._lock():
                    if self.f_config.exists() and read_json(self.f_config) is None:
                        return False, "state/config.json не читается — не перезаписываю его."
                    raw = read_json(self.f_config) or {}
                    raw[key] = m
                    write_json(self.f_config, raw)
                    st = self.load()
            except (Busy, OSError) as e:
                return False, f"Не получилось сохранить настройку: {clean(e, 120)}"
            self.log("voice config", f"{key} = {m}")
            playing = bool(st["now"]) and self.alive()
            if playing:
                self.ensure_watcher()
            vc = self.voice_config()
            if key == "voice_duck":
                return True, (f"Приглушение на мой голос включено: пока говорю вслух, музыка тише "
                              f"(×{self._num(vc['voice_duck_level'])})." if m else
                              "Приглушение на мой голос выключено" + (" — громкость вернётся за пару секунд."
                                                                      if st["voice_ducked"] else "."))
            if m:
                return True, "Пауза на голосовой разговор включена."
            return True, ("Пауза на голосовой разговор выключена: в режиме «голос↔голос» музыка "
                          "играет как обычно" + (" — сейчас продолжу её." if st["paused_by"] == "voice" else "."))
        return True, "\n".join(self._voice_lines(self.load()))

    def set_duck_level(self, percent) -> tuple[bool, str]:
        """1.8.0, ползунок панели: до скольки процентов выбранной громкости музыка стихает, пока
        Хизер говорит вслух (voice_duck_level в state/config.json, 0–100 % → 0.0–1.0). Остальные
        ключи config.json не трогаются; идущее приглушение сторож плавно доводит до нового уровня."""
        try:
            v = int(round(float(percent)))
        except (TypeError, ValueError, OverflowError):
            return False, "Уровень приглушения — число от 0 до 100."
        if not 0 <= v <= 100:
            return False, "Уровень приглушения — от 0 до 100."
        self.ensure_voice_defaults()
        try:
            with self._lock():
                if self.f_config.exists() and read_json(self.f_config) is None:
                    return False, "state/config.json не читается — не перезаписываю его."
                raw = read_json(self.f_config) or {}
                raw["voice_duck_level"] = round(v / 100, 2)
                write_json(self.f_config, raw)
                st = self.load()
                self._publish_locked(st)
        except (Busy, OSError) as e:
            return False, f"Не получилось сохранить настройку: {clean(e, 120)}"
        self.log("voice config", f"voice_duck_level = {v / 100:.2f}")
        return True, f"Пока я говорю, музыка звучит на {v} % от выбранной громкости."

    def _mode_line(self, mi: dict) -> str:
        if mi["source"] == "manual":
            line = f"Режим «голос↔голос» включён вручную (music_voice_mode) с {hhmm(mi['manual_at'])}"
            if mi["problem"]:
                line += f"; {mi['problem']}"
            return line
        if mi["problem"]:
            return f"Режим чата неизвестен: {mi['problem']} — пауза на голосовой разговор не действует"
        src = {"phone": ", с телефона", "pc": ", на компьютере"}.get(mi["src"] or "", "")
        if mi.get("unknown"):
            return (f"Режим чата (из файла): «{mi['unknown']}» — незнакомый режим, считаю обычным "
                    f"(не голосовым); {self._src_words(mi)}")
        return f"Режим чата (из файла): «{mi['name']}»{src}" + (" — это голосовой разговор" if mi["talk"] else "") + \
            f"; {self._src_words(mi)}"

    def _voice_lines(self, st: dict) -> list[str]:
        """Настройки голоса и что сейчас: для music_duck status, music_duck_voice, music_voice_mode."""
        vc = self.voice_config()
        n = self._num
        mi = self.voice_mode(st)
        lines = [
            f"Приглушение на мой голос: {'включено' if vc['voice_duck'] else 'выключено'} (до "
            f"×{n(vc['voice_duck_level'])} от выбранной громкости; голос звучит {n(vc['voice_duck_threshold_s'])} с "
            f"— тише за {n(vc['voice_duck_fade_out_s'])} с; стих на {n(vc['voice_duck_hold_s'])} с — громче за "
            f"{n(vc['voice_duck_fade_in_s'])} с).",
            f"Пауза на голосовой разговор (talk, walk): {'включена' if vc['talk_pause'] else 'выключена'} "
            f"(затухание {n(vc['talk_pause_fade_out_s'])} с, нарастание {n(vc['talk_pause_fade_in_s'])} с; "
            f"пауза дольше {n(self.config()['duck_max_pause_h'])} ч — остановка).",
            self._mode_line(mi) + f" (файл: {self.mode_file}).",
        ]
        vp = st["voice_pause"]
        if st["paused_by"] == "voice" and vp:
            lines.append(f"Сейчас пауза на голосовой разговор с {hhmm(vp['at'])} — продолжу сама, когда он "
                         f"кончится; остановлю в {hhmm(vp['at'] + self.config()['duck_max_pause_h'] * 3600)}, "
                         f"если не кончится.")
        elif st["voice_hold"] and mi["talk"]:
            lines.append("Музыку продолжили во время разговора по просьбе (force) — до его конца паузы на него нет.")
        if st["voice_ducked"] and st["now"]:
            lines.append(f"Сейчас музыка приглушена на мой голос: {n(self._eff_volume(st))} из {st['volume']}.")
        return lines

    # ------------------------------------------------------------ загрузка
    def _cached(self, vid: str | None) -> Path | None:
        return self._cached_files({vid}).get(vid) if isinstance(vid, str) else None

    def _cached_files(self, ids: set[str]) -> dict[str, Path]:
        ids = {vid for vid in ids if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", vid)}
        if not ids:
            return {}
        try:
            with os.scandir(self.music_dir) as entries:
                files = {}
                for e in entries:
                    vid, _, ext = e.name.partition(".")
                    if vid not in ids or not ext or "." in ext or ("." + ext) in PARTIAL_SUFFIXES:
                        continue
                    try:
                        st = e.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if stat.S_ISREG(st.st_mode) and st.st_size > 0:
                        files.setdefault(vid, Path(e.path))
                return files
        except OSError:
            return {}

    def fetch(self, entry: dict, timeout: float | None = None) -> dict:
        """Скачать дорожку (или взять уже скачанную) → {id, title, artist, duration, file, query}.
        Загрузки идут строго по одной (замок state/download.lock): так сторож, качающий следующую
        заранее, и music_next не пишут один файл вдвоём. timeout — предел одной загрузки
        (1.10.0: когда играть нечего, долгую бросаем и берём следующую кандидатку)."""
        self._dirs()
        vid = entry.get("id")
        cached = self._cached(vid)
        if cached:
            # уже скачана (запас радио, загрузка заранее) — не ждём чужую загрузку под замком:
            # так ⏭ срабатывает сразу, даже пока сторож качает следующую дорожку запаса
            return self._from_cache(entry, vid, cached)
        try:
            with FileLock(self.state_dir / "download.lock", DOWNLOAD_TIMEOUT + 30):
                vid = entry.get("id")
                if not vid and entry.get("uid"):          # пока ждали, её могли скачать заранее
                    for e in self.load()["queue"]:
                        if e.get("uid") == entry["uid"] and e.get("id"):
                            vid = e["id"]
                return self._fetch(entry, vid, timeout)
        except Busy:
            raise MusicError("другая загрузка идёт слишком долго") from None

    # ------------------------------------------------------------ 1.9.0: бережный YouTube
    def yt_blocked(self) -> float:
        """До какого времени YouTube на перерыве (0 — перерыва нет)."""
        until = (read_json(self.f_youtube) or {}).get("until")
        return float(until) if isinstance(until, (int, float)) and until > self.clock() else 0.0

    def _yt_before(self) -> None:
        """Перед каждым обращением к YouTube: перерыв — не ходить вовсе; иначе выдержать паузу."""
        st = read_json(self.f_youtube) or {}
        until = self.yt_blocked()
        if until:
            raise MusicError(f"YouTube на перерыве до {hhmm(until)} (принял нас за бота) — к нему "
                             f"пока не хожу")
        last = st.get("last")
        if self.yt_gap > 0 and isinstance(last, (int, float)):
            wait = self.yt_gap - (time.time() - float(last))
            if 0 < wait <= self.yt_gap:
                time.sleep(wait)
        st["last"] = time.time()
        try:
            write_json(self.f_youtube, st)
        except OSError:
            pass

    def _yt_after(self, err: str, ok: bool) -> bool:
        """После обращения: ответ «вы не бот?» — перерыв (каждый следующий длиннее); удача —
        счёт перерывов сброшен. → начался ли перерыв."""
        st = read_json(self.f_youtube) or {}
        if BOT_RE.search(err or ""):
            n = int(st.get("strikes") or 0) + 1
            pause = YT_BLOCK_STEPS[min(n, len(YT_BLOCK_STEPS)) - 1]
            st.update(strikes=n, until=self.clock() + pause)
            self.log("youtube", f"просит подтвердить, что мы не бот: перерыв {int(pause // 60)} мин "
                                f"(до {hhmm(st['until'])}), играю с диска и с SoundCloud. Ответ: "
                                f"{self._bot_line(err)}")
        elif ok and st.get("strikes"):
            st.update(strikes=0, until=None)
        else:
            return False
        try:
            write_json(self.f_youtube, st)
        except OSError:
            pass
        return bool(st.get("until"))

    @staticmethod
    def _bot_line(err: str) -> str:
        """Строка ответа YouTube для журнала — без ссылок."""
        line = next((ln for ln in (err or "").splitlines() if BOT_RE.search(ln)), "")
        return clean(re.sub(r"https?://\S+", "<ссылка>", line), 160)

    @staticmethod
    def _has_proxy() -> bool:
        return any(v for k, v in os.environ.items() if k.lower() in PROXY_ENV)

    def _yt_run(self, cmd: list[str], timeout: float) -> tuple[int, str, str]:
        """1.10.0: обращение к YouTube привычным путём (state/youtube.json "route": через прокси
        или напрямую). Ответ «вы не бот?» — сразу второй путь: сработал — он и становится
        привычным, перерыва нет. Не сработал — возвращается первый ответ (дальше — перерыв)."""
        st = read_json(self.f_youtube) or {}
        both = self._has_proxy()
        direct = both and st.get("route") == "direct"
        cwd = str(self.music_dir)
        rc, out, err = self.host.run(cmd, timeout=timeout, cwd=cwd, direct=direct)
        if not both or not BOT_RE.search(err or ""):
            return rc, out, err
        was, other = ("напрямую", "через прокси") if direct else ("через прокси", "напрямую")
        self.log("youtube", f"{was} ответил «вы не бот?» ({self._bot_line(err)}) — пробую {other}")
        rc2, out2, err2 = self.host.run(cmd, timeout=timeout, cwd=cwd, direct=not direct)
        if rc2 in (0, 101) and out2.strip() and not BOT_RE.search(err2 or ""):
            st = read_json(self.f_youtube) or {}
            st["route"] = "proxy" if direct else "direct"
            try:
                write_json(self.f_youtube, st)
            except OSError:
                pass
            self.log("youtube", f"{other} прошло — дальше хожу так")
            return rc2, out2, err2
        return rc, out, err

    @staticmethod
    def _sc_words(text: str) -> set[str]:
        return {w for w in re.findall(r"\w{3,}", str(text or "").casefold())
                if w not in ("full", "album", "official", "audio", "video", "the", "and", "ost",
                             "visualiser", "visualizer", "music", "lyrics", "remastered")}

    def _sc_fits(self, want: str, entry: dict, info: dict) -> bool:
        """То ли нашлось на SoundCloud: слова названия, длина и «альбом — не одна песня»."""
        words = self._sc_words(want)
        got = self._sc_words(f"{info.get('title') or ''} {info.get('uploader') or ''}")
        if not words or len(words & got) < math.ceil(SC_WORDS_SHARE * len(words)):
            return False
        d = info.get("duration")
        d = float(d) if isinstance(d, (int, float)) and not isinstance(d, bool) else None
        w = entry.get("duration")
        w = float(w) if isinstance(w, (int, float)) and not isinstance(w, bool) and w > 0 else None
        if w is not None and d is not None and abs(d - w) > max(20.0, SC_DURATION_TOL * w):
            return False
        if w is None and d is not None and d < SC_ALBUM_MIN and radio.album_title(want):
            return False
        return True

    def _fetch_soundcloud(self, entry: dict, vid: str | None = None,
                          timeout: float = DOWNLOAD_TIMEOUT) -> dict | None:
        """Та же дорожка с SoundCloud (второй источник). None — не нашлась или нашлось не то
        (_sc_fits). 1.10.0: дорожка получает номер — ролика YouTube, который она заменяет (vid), или
        свой "sc-<id>" — и meta.json: кэш и история узнают её, второй раз она не качается."""
        want = entry.get("title") if vid else None
        want = want or " ".join(str(x) for x in (entry.get("artist"), entry.get("title")) if x).strip() \
            or str(entry.get("query") or "")
        want = clean(want, 150)
        if not self._sc_words(want):
            return None
        cmd = ["nice", "-n", "19", "yt-dlp", "--ignore-config", "--no-cache-dir",
               "--no-cookies", "--no-cookies-from-browser", "--no-playlist", "--no-mtime",
               "--no-progress", "--no-warnings", "--no-simulate", "--max-downloads", "1",
               "--match-filter", f"duration >=? {SC_MIN_SECONDS} & duration <=? {MAX_TRACK_SECONDS}",
               "--max-filesize", MAX_FILESIZE, "-f", "bestaudio/best",
               "--socket-timeout", "20", "--retries", "2", "--concurrent-fragments", "4",
               "-P", str(self.music_dir), "-o", "sc-%(id)s.%(ext)s",
               "--print", "after_move:%(.{id,title,artist,creator,track,uploader,channel,duration,filepath})j",
               "--", f"scsearch2:{want}"]
        # напрямую, а если так не вышло (сеть, блокировка) — через прокси
        info = None
        deadline = time.monotonic() + timeout
        for direct in ((True, False) if self._has_proxy() else (False,)):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            rc, out, _ = self.host.run(cmd, timeout=min(remaining, SC_DIRECT_TIMEOUT) if direct else remaining,
                                       cwd=str(self.music_dir), direct=direct)
            for line in out.splitlines():
                if line.strip().startswith("{"):
                    try:
                        obj = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(obj, dict) and obj.get("filepath"):
                        info = obj
            if info is not None or rc in (0, 101):
                break                        # нашлось — или честно «ничего нет»: второй путь не нужен
        if info is None:
            return None
        try:
            path = Path(str(info["filepath"])).resolve()
        except (OSError, RuntimeError):
            return None
        if path.parent != self.music_dir.resolve() or not path.is_file():
            return None
        actual = {"title": clean(info.get("track") or info.get("title"), 200),
                  "artist": guess_artist(info), "duration": info.get("duration")}
        catalogued = bool(entry.get("recording_mbid") or entry.get("catalog_id"))
        fits = recommendations.media_matches(entry, actual) if catalogued else self._sc_fits(want, entry, info)
        if fits and not catalogued and (entry.get("artist_key") or entry.get("radio")):
            artist = entry.get("artist")
            fits = (radio.single_track(actual["title"], actual["duration"])
                    and radio.artist_matches(actual, radio.artist_key(artist))
                    and radio._track_key(actual["title"], artist) == radio._track_key(entry.get("title"), artist))
        if not fits:
            try:
                path.unlink()                # нашлось другое — не подсовывать
            except OSError:
                pass
            self.log("soundcloud", f"нашлось не то — не беру: искала «{clean(want, 60)}», "
                                   f"нашлось «{clean(info.get('title'), 60)}»")
            return None
        source_id = f"sc-{info.get('id') or ''}"
        tid = vid if vid and ID_RE.match(vid) else source_id
        if not SC_ID_RE.fullmatch(source_id) or len(path.suffixes) != 1:
            try:
                path.unlink()
            except OSError:
                pass
            return None
        if tid == vid:                       # под номером ролика: кэш найдёт её вместо YouTube
            dst = path.with_name(tid + path.suffix)
            try:
                os.replace(path, dst)
            except OSError:
                return None
            path = dst
        title = clean((entry.get("title") if vid else None) or info.get("track")
                      or info.get("title") or want, 200)
        track = {"id": tid, "title": title, "artist": actual["artist"],
                 "found": actual["title"],
                 "source_id": source_id,
                 "duration": info.get("duration"), "file": str(path), "query": entry.get("query")}
        try:
            write_json(self.music_dir / f"{tid}.meta.json",
                       {**{k: track[k] for k in ("id", "title", "artist", "duration", "found", "source_id")},
                        "source": "soundcloud"})
        except OSError:
            pass
        self.log("soundcloud", f"взяла со второго источника: {clean(info.get('title'), 80)} [{tid}]")
        return track

    def _fetch(self, entry: dict, vid: str | None, timeout: float | None = None) -> dict:
        query = entry.get("query")
        limit = float(timeout or DOWNLOAD_TIMEOUT)
        cached = self._cached(vid)
        if cached:
            return self._from_cache(entry, vid, cached)
        if entry.get("soundcloud_only") is True or (vid and SC_ID_RE.match(vid)):
            alt = self._fetch_soundcloud(entry, timeout=limit)
            if alt:
                return alt
            raise MusicError("на SoundCloud такой дорожки больше не нашлось")
        try:
            self._yt_before()
        except MusicError as e:              # YouTube на перерыве — второй источник
            if entry.get("catalog_match") is True:
                raise
            alt = self._fetch_soundcloud(entry, vid, timeout=limit)
            if alt:
                return alt
            raise MusicError(f"{e}; на SoundCloud такой дорожки не нашлось") from None
        target = f"https://www.youtube.com/watch?v={vid}" if vid else f"ytsearch3:{query}"
        cmd = ["nice", "-n", "19", "yt-dlp", "--ignore-config", "--no-cache-dir",
               "--no-cookies", "--no-cookies-from-browser", "--no-playlist", "--no-mtime",
               "--no-progress", "--no-warnings", "--no-simulate", "--max-downloads", "1",
               "--match-filter", f"!is_live & duration <=? {MAX_TRACK_SECONDS}",
               "--max-filesize", MAX_FILESIZE, "-f", "bestaudio/best",
               "--socket-timeout", "20", "--retries", "3", "--throttled-rate", THROTTLED_RATE,
               "-P", str(self.music_dir), "-o", "%(id)s.%(ext)s",
               "--print", "after_move:%(.{id,title,artist,creator,track,uploader,channel,duration,filepath})j",
               "--", target]
        rc, out, err = self._yt_run(cmd, limit)
        info = None
        for line in out.splitlines():
            line = line.strip()
            if line.startswith("{"):
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if isinstance(obj, dict) and obj.get("filepath"):
                    info = obj
        if info is None:
            if rc == 124:
                raise MusicError("yt-dlp не уложился в 3 минуты" if limit >= DOWNLOAD_TIMEOUT else
                                 f"загрузка идёт дольше {int(limit)} с — беру другую")
            if rc == 127:
                raise MusicError(clean(err, 200))
            errs = [ln for ln in err.splitlines() if "ERROR" in ln] or err.splitlines()[-1:]
            if rc not in (0, 101) and errs:
                # 1.9.0: «вы не бот?» — перерыв для YouTube и второй источник. Обычный отказ по
                # одной дорожке (403) — как раньше: радио возьмёт следующую кандидатку.
                if self._yt_after(err, ok=False) and entry.get("catalog_match") is not True:
                    alt = self._fetch_soundcloud(entry, vid, timeout=limit)
                    if alt:
                        return alt
                raise MusicError("yt-dlp: " + clean(errs[-1], 240))
            raise MusicError("ничего подходящего не нашлось (или всё длиннее 3 часов, или прямые эфиры)")
        try:
            path = Path(str(info["filepath"])).resolve()
        except (OSError, RuntimeError):
            raise MusicError("yt-dlp вернул странный путь") from None
        if path.parent != self.music_dir.resolve() or not path.is_file():
            raise MusicError("yt-dlp положил файл не туда или не скачал его")
        self._yt_after("", ok=True)
        vid2 = str(info.get("id") or "")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", vid2):
            vid2 = None
        track = {"id": vid2, "title": clean(info.get("track") or info.get("title") or query, 200),
                 "artist": guess_artist(info), "duration": info.get("duration"),
                 "file": str(path), "query": query}
        if entry.get("recording_mbid") or entry.get("catalog_id"):
            track.update(self._youtube_recording_metadata(info))
            if entry.get("catalog_match") is not True and not track["found"]:
                track["found"] = track["title"]
        if vid2:
            try:
                write_json(self.music_dir / f"{vid2}.meta.json",
                           {k: track[k] for k in ("id", "title", "artist", "duration", "found", *CATALOG_MEDIA_FIELDS)
                            if k in track})
            except OSError:
                pass
        return track

    def _from_cache(self, entry: dict, vid: str, cached: Path) -> dict:
        query = entry.get("query")
        meta = read_json(cached.with_name(f"{vid}.meta.json")) or {}
        try:
            os.utime(cached)              # свежая — не попадёт под суточную чистку
        except OSError:
            pass
        title = clean(meta.get("title") or entry.get("title") or query, 200)
        fields = {k: entry[k] if entry.get(k) is not None else meta.get(k)
                  for k in (*RECORDING_FIELDS, *RECOMMENDATION_FIELDS, "found")}
        if entry.get("catalog_match") is True:
            fields.update({k: meta.get(k) for k in ("found", *CATALOG_MEDIA_FIELDS)})
        return {**{k: v for k, v in fields.items() if v is not None}, "id": vid, "title": title,
                "artist": clean(source_artist(title, clean(meta.get("artist") or entry.get("artist"), 100)), 100),
                "duration": meta.get("duration"), "file": str(cached), "query": query}

    def _audio_identity(self, track: dict) -> None:
        """Отпечаток первых 90 секунд, если установлен Chromaprint. В сеть он не уходит."""
        if track.get("audio_key") or not radio.single_track(track.get("title"), track.get("duration")):
            return
        path = Path(str(track.get("file") or ""))
        try:
            if not path.is_file() or path.stat().st_size < 32 * 1024:
                return
            rc, out, _ = self.host.run(["nice", "-n", "19", "fpcalc", "-json", "-length", "90", str(path)],
                                       timeout=8)
            fingerprint = json.loads(out).get("fingerprint") if out else None
        except (OSError, AttributeError, ValueError):
            return
        # Некоторые версии fpcalc печатают полный результат и код 3 при EOF.
        if rc in (0, 3) and isinstance(fingerprint, str) and len(fingerprint) >= 100:
            track["audio_key"] = hashlib.sha256(fingerprint.encode("ascii", errors="replace")).hexdigest()

    def library_max_bytes(self) -> int:
        raw = (self._json_cached(self.f_config) or {}).get("library_max_gb")
        gb = float(raw) if isinstance(raw, (int, float)) and not isinstance(raw, bool) \
            and math.isfinite(raw) else LIBRARY_MAX_GB
        return int(min(LIBRARY_LIMITS[1], max(LIBRARY_LIMITS[0], gb)) * 1024 ** 3)

    def cleanup(self) -> int:
        """1.9.0: tmp/music — библиотека, а не кэш на сутки. Удаляются только недокачанные обрывки
        старше суток и — когда папка больше library_max_gb — дорожки, которые дольше всех не
        звучали (время файла освежается при каждом проигрывании). То, что играет и ждёт в
        очереди, не трогается. Только файлы прямо в папке, без шаблонов оболочки и подпапок.
        Зовут music_play, music_stop и сторож раз в час. В журнал — сколько файлов и мегабайт,
        без названий."""
        st = self.load()
        keep = {e["id"] for e in self.load_starters()}
        for t in [st.get("now")] + list(st.get("queue") or []):
            if isinstance(t, dict) and t.get("id"):
                keep.add(str(t["id"]))
            if isinstance(t, dict) and t.get("file"):
                keep.add(Path(str(t["file"])).name.split(".", 1)[0])
        now = time.time()
        removed = freed = 0
        try:
            entries = list(os.scandir(self.music_dir))
        except OSError:
            return 0
        groups: dict[str, dict] = {}         # id дорожки → {size, mtime, paths}
        for e in entries:
            try:
                s = e.stat(follow_symlinks=False)
            except OSError:
                continue
            if not (stat.S_ISREG(s.st_mode) or stat.S_ISLNK(s.st_mode)):
                continue
            size = s.st_size if stat.S_ISREG(s.st_mode) else 0
            if e.name.endswith(PARTIAL_SUFFIXES) or ".part-" in e.name:
                if now - s.st_mtime > KEEP_SECONDS:
                    try:
                        os.unlink(e.path)
                        removed += 1
                        freed += size
                    except OSError:
                        pass
                continue
            g = groups.setdefault(e.name.split(".", 1)[0], {"size": 0, "mtime": 0.0, "paths": []})
            g["size"] += size
            g["paths"].append((e.path, size))
            if not e.name.endswith(".meta.json"):
                g["mtime"] = max(g["mtime"], s.st_mtime)
        total = sum(g["size"] for g in groups.values())
        limit = self.library_max_bytes()
        for key, g in sorted(groups.items(), key=lambda kv: kv[1]["mtime"]):
            if total <= limit:
                break
            if key in keep:
                continue
            for path, size in g["paths"]:
                try:
                    os.unlink(path)
                    removed += 1
                    freed += size
                except OSError:
                    continue
            total -= g["size"]
        if removed:
            self.log("cleanup", f"удалено файлов: {removed}, освобождено {freed / 1048576:.0f} МБ")
        return removed

    def _library_candidates(self, ctx: radio.Context, *, verified_only: bool = False,
                            familiar_only: bool = False, fingerprinted: bool = False) -> list[dict]:
        """Готовые отдельные треки с теми же ограничениями, что у сетевого радио."""
        found = []
        try:
            with os.scandir(self.music_dir) as entries:
                metas = {e.name[:-len(".meta.json")]: Path(e.path) for e in entries if e.name.endswith(".meta.json")}
        except OSError:
            return []
        catalog = {}
        if verified_only:
            pools = (read_json(self.f_catalog) or {}).get("pools")
            if isinstance(pools, dict):
                for name, pool in pools.items():
                    tracks = pool.get("tracks") if isinstance(pool, dict) else None
                    for entry in tracks if isinstance(tracks, list) else []:
                        if not isinstance(entry, dict):
                            continue
                        artist, title = entry.get("artist"), entry.get("title")
                        mbid, catalog_id = entry.get("recording_mbid"), entry.get("catalog_id")
                        if (isinstance(artist, str) and isinstance(title, str)
                                and (isinstance(mbid, str) and recommendations.MBID.fullmatch(mbid)
                                     or isinstance(catalog_id, str) and re.fullmatch(r"deezer:[1-9]\d*", catalog_id))):
                            catalog.setdefault(recommendations.recording_key(artist, title), []).append(
                                {**entry, "catalog_pool": name})
        for vid in self._cached_files({vid for vid in metas if radio.MEDIA_ID_RE.fullmatch(vid)}):
            meta = read_json(metas[vid]) or {}
            if fingerprinted and not meta.get("audio_key"):
                continue
            title, artist = clean(meta.get("title"), 200), clean(meta.get("artist"), 100)
            k = radio.artist_key(artist)
            if (not title or not k or not ctx.can_play(k) or ctx.is_compilation(artist)
                    or not radio.single_track(title, meta.get("duration"))
                    or not radio.artist_matches({"title": title, "artist": artist}, k)):
                continue
            catalogued = bool(meta.get("recording_mbid") or meta.get("catalog_id"))
            if verified_only and not catalogued:
                matches = catalog.get(recommendations.recording_key(artist, meta.get("found") or title), ())
                match = next((entry for entry in matches if recommendations.media_matches(entry, meta)), None)
                if match is None:
                    continue
                meta.update({key: match[key] for key in ("recording_mbid", "catalog_id", "catalog_pool") if match.get(key)})
                meta["feature_tags"] = match.get("tags") or meta.get("feature_tags") or []
                catalogued = True
            c = {**meta, "id": vid, "title": title, "artist": artist, "artist_key": k,
                 "kind": "liked" if k in ctx.liked else "explore", "vein": LIBRARY_VEIN,
                 "query": f"{artist} {title}".strip(), "tags": list(meta.get("feature_tags") or [])[:5]}
            if familiar_only and (not ctx.prefs.radio_familiar(c) or ctx.prefs.radio_rejected(c)):
                continue
            if familiar_only:
                c["kind"] = "liked"
            if (ctx.recently_played(c) or ctx.titles.match(c.get("found") or title, soft=True, catalogued=catalogued)
                    or ctx.disliked_track(c) or (ctx.prefs and ctx.prefs.radio_avoided_genre(c))):
                continue
            found.append(c)
        found.sort(key=lambda c: ctx.rank(c))
        out, artists = [], set()
        for c in found:
            if c["artist_key"] in artists:
                continue
            artists.add(c["artist_key"])
            out.append(c)
        return out[:12]

    # ------------------------------------------------------------ mpv
    def pids(self) -> list[int]:
        """Наши mpv: с нашим сокетом, а также mpv прежней версии (сокет в state/), чтобы после
        обновления модуля его можно было остановить."""
        return mpv_pids(self.sock, self.legacy_sock)

    def alive(self) -> bool:
        return bool(self.pids())

    def ipc(self, *command, timeout: float = 2.0):
        return ipc(self.sock, *command, timeout=timeout)

    def stream_present(self, inputs: list | None = None) -> bool:
        inputs = self.sink_inputs() if inputs is None else inputs
        return bool(inputs) and any(self.is_ours(si) for si in inputs)

    def kill(self, fade: float = 0.0) -> None:
        """Мягко погасить все наши mpv: затухание, quit, потом SIGTERM и SIGKILL."""
        pids = self.pids()
        if pids and fade > 0:
            try:
                vol = float(self.ipc("get_property", "volume", timeout=1.0))
                steps = max(1, int(fade / 0.1))
                for i in range(1, steps + 1):
                    self.ipc("set_property", "volume", round(vol * (1 - i / steps), 1), timeout=1.0)
                    time.sleep(fade / steps)
            except (IpcError, TypeError, ValueError):
                pass
        if pids:
            try:
                self.ipc("quit", timeout=1.0)
            except IpcError:
                pass
            for sig in (None, signal.SIGTERM, signal.SIGKILL):
                if sig is not None:
                    for pid in self.pids():      # каждый раз заново: pid проверен по сокету
                        try:
                            os.kill(pid, sig)
                        except OSError:
                            pass
                deadline = time.monotonic() + 2.0
                while self.pids() and time.monotonic() < deadline:
                    time.sleep(0.05)
                if not self.pids():
                    break
        for sock in (self.sock, self.legacy_sock):
            try:
                if stat.S_ISSOCK(os.lstat(sock).st_mode):
                    os.unlink(sock)
            except OSError:
                pass

    def _mpv_log_tail(self) -> str:
        try:
            lines = [ln for ln in self.f_mpvlog.read_text("utf-8", "replace").splitlines() if ln.strip()]
        except OSError:
            return ""
        return clean(" / ".join(lines[-3:]), 240)

    def _spawn_verified(self, track: dict, loop: bool, volume: int) -> tuple[int | None, str]:
        """Запустить mpv и убедиться, что он жив и звучит в PipeWire. (pid, "") или (None, причина)."""
        cmd = ["mpv", "--no-config", "--no-video", "--no-input-terminal", "--idle=no",
               "--force-window=no", "--audio-display=no", f"--audio-client-name={CLIENT}",
               f"--title={CLIENT}", f"--force-media-title={clean(display(track), 200)}",
               f"--input-ipc-server={self.sock}", f"--volume={round(float(volume), 1):g}", "--volume-max=100",
               f"--loop-file={'inf' if loop else 'no'}", "--msg-level=all=error",
               "--", str(track["file"])]
        try:
            pid = self.host.spawn(cmd, log_path=self.f_mpvlog, cwd=str(self.state_dir))
        except OSError as e:
            return None, f"mpv не запустился: {clean(e.strerror or e, 120)}"
        # 1.5.1: ждём до verify_seconds (длинный файл открывается дольше) и смотрим на СВОЙ pid:
        # провал — только если этот процесс умер или за всё время не ответил и не зазвучал
        deadline = time.monotonic() + self.verify_seconds
        ipc_ok = False
        while True:
            if not pid_alive(pid):
                tail = self._mpv_log_tail()
                self._kill_spawned(pid)          # вдруг он успел что-то породить
                return None, "mpv завершился при запуске" + (f": {tail}" if tail else "") + \
                    ". Музыка не играет."
            if not ipc_ok:
                try:
                    self.ipc("get_property", "pid", timeout=0.5)
                    ipc_ok = True
                except IpcError:
                    pass
            if ipc_ok and self._stream_of(pid):
                return pid, ""
            if time.monotonic() >= deadline:
                why = "в PipeWire не появился его звук" if ipc_ok else "он не ответил по IPC"
                self._kill_spawned(pid)
                return None, (f"mpv запустился, но за {self._num(self.verify_seconds)} с {why}; "
                              f"я его закрыла. Музыка не играет.")
            time.sleep(VERIFY_POLL)

    @staticmethod
    def _stream_pid(si: dict) -> int | None:
        try:
            v = int(Player._props(si).get("application.process.id"))
            return v if v > 0 else None
        except (TypeError, ValueError):
            return None

    def _stream_of(self, pid: int, inputs: list | None = None) -> bool:
        """Есть ли в PipeWire поток heather-music именно этого процесса. Поток без
        application.process.id (так бывает) считается его, если наш mpv жив один."""
        inputs = self.sink_inputs() if inputs is None else inputs
        for si in inputs or []:
            if not self.is_ours(si):
                continue
            sp = self._stream_pid(si)
            if sp == pid or (sp is None and self.pids() == [pid]):
                return True
        return False

    def _own_cmd(self, cmd: list[bytes], session: int | None = None, pid: int | None = None) -> bool:
        """Процесс — наш mpv: в командной строке имя потока heather-music и наш сокет (или он
        из сессии, которую мы сами запустили). mpv других копий модуля (свой сокет) не наши."""
        if f"--audio-client-name={CLIENT}".encode() not in cmd:
            return False
        socks = {f"--input-ipc-server={s}".encode() for s in (self.sock, self.legacy_sock)}
        return bool(socks.intersection(cmd)) or (session is not None and pid is not None
                                                 and proc_session(pid) == session)

    def _session_pids(self, session: int) -> list[int]:
        """Живые процессы сессии session (запущенный нами mpv — её лидер, его дети — в ней же,
        даже если он сам уже умер)."""
        out = []
        try:
            entries = os.listdir("/proc")
        except OSError:
            return out
        for e in entries:
            if e.isdigit() and int(e) != os.getpid() and proc_session(int(e)) == session \
                    and pid_alive(int(e)):
                out.append(int(e))
        return out

    def _signal_pids(self, pids, check) -> None:
        """SIGTERM, 2 с, SIGKILL. Перед каждым сигналом заново проверяется, что pid всё ещё
        наш (check(pid)): за это время pid мог достаться другому процессу."""
        for sig in (signal.SIGTERM, signal.SIGKILL):
            left = [p for p in pids if pid_alive(p) and check(p)]
            if not left:
                return
            for p in left:
                try:
                    os.kill(p, sig)
                except OSError:
                    pass
            deadline = time.monotonic() + 2.0
            while any(pid_alive(p) for p in left) and time.monotonic() < deadline:
                time.sleep(0.05)

    def _kill_spawned(self, pid: int) -> None:
        """Провал запуска: убить всё, что запустили, чтобы не осталось сироты, — сам pid, его
        сессию, все mpv с нашим сокетом и процессы потоков heather-music из PipeWire (их
        application.process.id), если это наш mpv (наш сокет или наша сессия)."""
        targets = {pid} | set(self._session_pids(pid)) | set(self.pids())
        for si in self.sink_inputs() or []:
            sp = self._stream_pid(si)
            if self.is_ours(si) and sp:
                targets.add(sp)
        targets.discard(os.getpid())
        self.kill()                              # по сокету: quit, TERM, KILL, сокет — долой
        self._signal_pids(sorted(targets),
                          lambda p: self._own_cmd(proc_cmdline(p), session=pid, pid=p))
        left = [p for p in targets if pid_alive(p) and self._own_cmd(proc_cmdline(p), session=pid, pid=p)]
        if left:
            self.log("play failed", f"не смогла убить процессы mpv: {left}")

    # ------------------------------------------------------------ сироты (1.5.1)
    def _orphan_track(self, pid: int) -> dict | None:
        """Восстановить дорожку живого mpv по его командной строке: файл (после «--») должен
        лежать в нашей папке музыки, название — из .meta.json или --force-media-title.
        → {track…, loop} или None (управлять им нельзя: чужой файл, старый сокет)."""
        cmd = proc_cmdline(pid)
        if f"--input-ipc-server={self.sock}".encode() not in cmd:
            return None                          # сокет 1.0.0 в state/ — по IPC его не вести
        args = [a.decode("utf-8", "replace") for a in cmd if a]
        try:
            f = Path(args[args.index("--") + 1])
        except (ValueError, IndexError):
            return None
        opt = {}
        for a in args[:args.index("--")]:
            if a.startswith("--") and "=" in a:
                k, v = a[2:].split("=", 1)
                opt[k] = v
        try:
            rf = f.resolve()
            if rf.parent != self.music_dir.resolve() or not rf.is_file():
                return None
        except (OSError, RuntimeError):
            return None
        vid = rf.name.split(".", 1)[0]
        vid = vid if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", vid) else None
        meta = (read_json(rf.with_name(f"{vid}.meta.json")) if vid else None) or {}
        mt = clean(opt.get("force-media-title"), 200)
        title, artist = clean(meta.get("title"), 200), clean(meta.get("artist"), 100)
        if not title:
            title = mt
            if not artist and " — " in mt:       # display(): «исполнитель — название»
                artist, title = (x.strip() for x in mt.split(" — ", 1))
        return {"id": vid, "title": title or rf.name, "artist": artist,
                "duration": meta.get("duration"), "file": str(rf), "query": None,
                "loop": opt.get("loop-file") == "inf"}

    def _tracked(self, st: dict) -> bool:
        """Записанный в состоянии mpv жив (запись старой версии без pid — считается живой)."""
        now = st["now"]
        if not now:
            return False
        pid = now.get("pid")
        if not (isinstance(pid, int) and not isinstance(pid, bool)):
            return True
        return pid_alive(pid) and pid in self.pids()

    def reconcile(self) -> str | None:
        """Найти живой наш mpv, которого нет в состоянии, и подхватить или остановить. Замок
        берётся ненадолго: если он занят (кто-то как раз запускает дорожку — его mpv ещё не
        записан), проверка пропускается до следующего раза. → что сделано или None."""
        if not self.pids():
            return None
        try:
            with self._lock(timeout=1.0):
                st = self.load()
                return self._reconcile_locked(st, self.clock())
        except Busy:
            return None

    def _reconcile_locked(self, st: dict, t: float) -> str | None:
        pids = self.pids()
        if not pids:
            return None
        now = st["now"]
        known = now.get("pid") if now else None
        if now and not (isinstance(known, int) and not isinstance(known, bool)):
            return None                          # запись старой версии без pid — считаем своей
        if now and known in pids:
            extra = [p for p in pids if p != known]
            if not extra:
                return None
            self._signal_pids(extra, lambda p: self._own_cmd(proc_cmdline(p)))
            msg = f"Остановила лишний mpv без присмотра (pid {', '.join(map(str, extra))})."
            self.log("orphan stopped", msg)
            return msg
        # в состоянии ничего не играет (или записанный mpv умер), а наш mpv звучит
        track = self._orphan_track(pids[0]) if len(pids) == 1 else None
        why = None
        if track is None:
            why = "им нельзя управлять" if len(pids) == 1 else f"их {len(pids)}"
        elif self.recording():
            why = "идёт запись экрана"
        else:
            try:
                if int(self.ipc("get_property", "pid", timeout=1.0)) != pids[0]:
                    why = "по сокету отвечает другой процесс"
            except (IpcError, TypeError, ValueError):
                why = "он не отвечает по IPC"
        if why:
            self.kill(fade=min(1.0, self.fade_seconds))
            msg = f"Нашла mpv, игравший без присмотра, и остановила: {why}."
            if now:
                st["last"] = now
                self._end_session(st, None)
            st["note"] = f"{msg} ({hhmm(t)})"
            self.save(st)
            self._publish_locked(st)
            self.log("orphan stopped", why)
            return msg
        pid = pids[0]
        pos = self._ipc_pos() or 0.0
        try:
            paused = bool(self.ipc("get_property", "pause", timeout=1.0))
        except IpcError:
            paused = False
        loop = track.pop("loop")
        same = bool(now) and now.get("file") == track["file"]
        started = (now or {}).get("started_at") if same else None
        if not self._num_ok(started):
            started = t - pos
        # 1.6.1: на паузе — какая это пауза (флаг из player.json или метки, иначе по звуку вокруг)
        pause_fields, pause_words = {"paused_by": None, "auto_paused": None, "voice_paused": False,
                                     "voice_pause": None}, ""
        if paused:
            pause_fields, pause_words = self._adopted_pause(st, track["file"], pid, same, started, t,
                                                            self.sink_inputs())
        if now and not same:
            st["last"] = now
        st["now"] = {**(now if same else track), "pid": pid, "started_at": started,
                     "loop": loop, "why": (now or {}).get("why") if same else
                     "подхватила: играла без присмотра", "source": (now or {}).get("source") if same
                     else "adopted"}
        st.update(autoplay=True, duck_hold=False, voice_hold=False, wait_since=None, radio_wait=None,
                  note=f"Подхватила в {hhmm(t)} музыку, игравшую без присмотра: «{display(track)}»" +
                  (f", {pause_words}." if pause_words else "."), **pause_fields)
        if not st["session_at"]:
            st["session_at"] = t
        self.save(st)
        # в историю — если этого звучания там нет (сравнение по id: файл назван id ролика); началось
        # оно не позже started (пауза сдвигает расчёт t - pos), поэтому окно — длина дорожки и запас
        try:
            span = float(track.get("duration") or 0)
        except (TypeError, ValueError):
            span = 0.0
        if not same and not self._played_since(track.get("id"), started - max(span, 3 * 3600) - 600):
            self._record_play(track, "play", None, started)
        self._publish_locked(st)
        self.log("orphan adopted", f"{display(track)} (pid {pid}" +
                 (f", пауза: {pause_fields['paused_by']}" if paused else "") + ")")
        if pause_fields["paused_by"] in ("auto", "voice"):
            self._duck_reset()           # отсчёт тишины — с этого момента
            self._voice_reset()
        return st["note"]

    def _start(self, track: dict, **kw) -> tuple[bool, str]:
        pending: list = []
        try:
            return self._start_locked(track, pending=pending, **kw)
        finally:
            self._commit_events(pending)     # пропуск или «дослушана» у прежней дорожки

    def _start_locked(self, track: dict, *, loop: bool, why: str | None, source: str,
                      pop_uid: str | None = None, force: bool = False, auto: bool = False,
                      radio_kind: str | None = None, how: str | None = None,
                      pending: list | None = None, back_t=None, back: bool = False) -> tuple[bool, str]:
        """Под замком, после загрузки (она бывает долгой) — все проверки заново: автопереход
        не отменён, запись ещё в очереди, нет записи экрана, хозяин не включил своё.
        how — как сменилась прежняя дорожка (next, play) — для сигнала «пропуск».
        back=True — это music_prev: прежняя дорожка не уходит в стек «назад», а встаёт первой в
        очередь (если играла), а back_t — какую запись стека убрать (к ней и вернулись)."""
        self._audio_identity(track)
        t = self.clock()
        pending = [] if pending is None else pending
        with self._lock():
            st = self.load()
            before = st["now"] or st["last"]         # для стека «назад»
            if auto and (not st["autoplay"] or not any(e.get("uid") == pop_uid for e in st["queue"])):
                self.log("auto cancelled", display(track))
                return False, AUTO_CANCELLED
            if radio_kind:
                queued = next((e for e in st["queue"] if e.get("uid") == pop_uid and e.get("radio")), None)
                if queued is None or queued is not st["queue"][0]:
                    return False, AUTO_CANCELLED
                queued.update({k: track[k] for k in ("id", "duration", "found", *RECORDING_FIELDS)
                               if track.get(k) is not None})
                removed = self._radio_tidy(st)
                if removed:
                    self.save(st)
                    if any(e is queued for e in removed):
                        return False, AUTO_CANCELLED
            if self.recording():
                return False, "Пока качала, началась запись экрана — не включаю. Музыка не играет."
            talk = self.talk_active(st)
            if talk and not force:
                return False, ("Пока качала, начался голосовой разговор — не включаю: на это время музыка "
                               "ждёт. Если хозяин прямо попросил — повтори с force=true.")
            if not force:
                inputs = self.sink_inputs()
                if inputs is None:
                    return False, "Не смогла проверить звук: pactl не ответил. Вслепую не включаю."
                busy = list(dict.fromkeys(self.foreign_audio(inputs)))
                if busy:
                    msg = ("Пока качала, хозяин включил своё: " + "; ".join(busy[:4]) +
                           ". Поверх не включаю. Если он прямо попросил — повтори с force=true.")
                    self.log("play refused", msg)
                    return False, msg
            if not Path(str(track.get("file") or "")).is_file():
                # файл убрали, пока шли проверки (запас радио после «не зашло» и т. п.)
                return False, FILE_GONE
            was = self.alive()
            if not was and not auto:
                # ручной запуск из тишины — новый сеанс: старый таймер сна и начало сеанса
                # к нему не относятся (продолжает сеанс только автопереход по очереди)
                st["sleep_at"] = None
                st["session_at"] = None
            if was:
                if st["now"] and how:
                    pending.append(self._track_event(st["now"], how, t, self._ipc_pos()))
                fast_next = how in ("next", "variety", "neutral") and radio_kind and self._similarity_trial()
                self.kill(fade=0.0 if fast_next else min(0.5, self.fade_seconds))
            elif st["now"] and how and not st["paused_by"]:
                # прежняя кончилась сама, а сторож ещё не успел это отметить
                pending.append(self._track_event(st["now"], "ended", t))
            if st["now"]:
                st["last"] = st["now"]
            cur = st["now"] if was else None         # music_prev вернёт её в очередь
            # 1.6.0: Хизер как раз говорит — новая дорожка начинается сразу приглушённой
            pid, err = self._spawn_verified(track, loop, self._eff_volume(st))
            if pid is None:
                st.update(now=None, autoplay=False, paused_by=None, session_at=None, sleep_at=None,
                          auto_paused=None, duck_hold=False, voice_paused=False, voice_pause=None,
                          voice_hold=False, voice_ducked=False, note=f"Не включилось ({hhmm(t)}): {err}")
                if pop_uid:
                    st["queue"] = [e for e in st["queue"] if e.get("uid") != pop_uid]
                if auto and st["radio"]:
                    self._radio_off(st)          # сеанс кончился — радио вместе с ним
                if back and cur:                 # прежнюю уже выключили — пусть не пропадёт
                    st["queue"] = ([self._requeue_entry(cur)] + st["queue"])[:QUEUE_MAX]
                self.save(st)
                self._publish_locked(st)
                self.log("play failed", f"{display(track)}: {err}")
                return False, err + (" Прежняя музыка уже выключена." if was else "")
            st["now"] = {**track, "pid": pid, "started_at": t, "loop": bool(loop),
                         "why": why, "source": source}
            if radio_kind:
                st["now"]["radio"] = radio_kind
            if not st.get("session_at"):
                st["session_at"] = t
            if pop_uid:
                st["queue"] = [e for e in st["queue"] if e.get("uid") != pop_uid]
            push = None
            if back:
                if cur:
                    st["queue"] = ([self._requeue_entry(cur)] + st["queue"])[:QUEUE_MAX]
            elif before and not same_track(before, track):
                push = self._back_entry(before)
            # новая дорожка снимает и автопаузу (её автопродолжение отменяется); с force её включили
            # поверх звука хозяина — пока он не стихнет, автопаузы не будет (duck_hold)
            # 1.6.0: и паузу на голосовой разговор; с force во время разговора — до его конца паузы
            # на него не будет (voice_hold)
            st.update(autoplay=True, paused_by=None, note=None, wait_since=None, radio_wait=None,
                      ui_error=None, auto_paused=None, duck_hold=bool(force), voice_paused=False,
                      voice_pause=None, voice_hold=bool(force and talk))
            if st["radio"] and self._similarity_trial():
                if how in ("next", "variety", "neutral"):
                    self._request_radio_refill(st)
                elif self._radio_ready(st) < RADIO_QUEUE_LOW_WATER:
                    st["radio_retry_at"] = None
            self.save(st)
            self._record_play(track, "radio" if radio_kind else source, radio_kind, t,
                              push=push, drop_t=back_t if back else None)
            if st["radio"] and self._radio_tidy(st):    # последовательность изменилась — запас сверить
                self.save(st)
            self._publish_locked(st)
            volume, qlen = st["volume"], len(st["queue"])
        self.log("play", f"{display(track)} [{track.get('id') or '-'}] ({source}"
                         f"{', зачем: ' + why if why else ''})")
        self.ensure_watcher()
        parts = [f"Играет «{display(track)}» ({fmt_dur(track.get('duration'))}), громкость {volume}, "
                 f"{'по кругу' if loop else 'один раз'}."]   # без «проверила: звук идёт»: она
        bad = self._disliked(track)
        if bad:
            parts.append(f"Внимание: эта дорожка у хозяина в «не зашло» ({bad}).")
        if qlen:
            parts.append(f"В очереди ещё {qlen}." + (" Текущая на повторе — очередь ждёт music_next."
                                                     if loop else ""))
        return True, " ".join(parts)

    def _disliked(self, track: dict) -> str | None:
        for d in self.load_taste()["dislikes"]:
            if same_track(d, track):
                return ru_date(d.get("date")) + (f", «{clean(d.get('note'), 80)}»" if d.get("note") else "")
        return None

    # ------------------------------------------------------------ сторож
    def watcher_running(self) -> bool:
        self._dirs()
        fd = os.open(self.f_watch, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
            return False
        except BlockingIOError:
            return True
        finally:
            os.close(fd)

    def ensure_watcher(self) -> None:
        if not self.spawn_watcher or self.watcher_running():
            return
        try:
            self.host.spawn([sys.executable, "-I", str(MODULE_DIR / "player.py"), "watch",
                             "--state-dir", str(self.state_dir), "--music-dir", str(self.music_dir),
                             "--mode-file", str(self.mode_file), "--voice-arg", self.voice_arg]
                            + ([] if self.desk_watch else ["--no-desk"]),
                            cwd=str(self.state_dir))
        except OSError as e:
            self.log("watcher", f"не запустился: {e}")

    def _end_session(self, st: dict, note: str | None, radio_too: bool = True) -> None:
        """Под замком: сеанс музыки кончился — таймер сна, начало сеанса, автопереход и «радио»
        снимаются вместе с ним."""
        st.update(now=None, autoplay=False, sleep_at=None, session_at=None, paused_by=None,
                  wait_since=None, note=note, auto_paused=None, duck_hold=False,
                  voice_paused=False, voice_pause=None, voice_hold=False, voice_ducked=False)
        if radio_too and st["radio"]:
            self._radio_off(st)

    @staticmethod
    def _stop_reason(st: dict, t: float) -> str | None:
        """Остановить ли музыку сейчас: только по таймеру сна. 1.7.1: предела 6 часов больше нет
 — без таймера сна сеанс идёт, пока его не
        остановят (music_stop, уход хозяина — пауза от Хизер, автопауза дольше 3 ч)."""
        if st["sleep_at"] and t >= float(st["sleep_at"]):
            return "сработал таймер сна"
        return None

    def _radio_need(self, st: dict, t: float) -> bool:
        """Под замком, mpv жив: нужен ли ещё один трек до целевого времени готовой очереди."""
        now = st["now"]
        if not (st["radio"] and st["autoplay"] and now) or now.get("loop"):
            return False
        if not self._similarity_trial() and (st["paused_by"] in ("voice", "auto") or self.talk_active(st)):
            return False
        if self._radio_buffer_full(st["queue"]) and not self._needs_ready_reserve(st):
            return False
        if t < float(st["radio_retry_at"] or 0) or self.recording():
            return False
        return True

    def tick(self) -> tuple[bool, dict | None]:
        """Один шаг сторожа. → (нужно ли сторожу жить дальше, работа для фонового потока:
        запись очереди для загрузки заранее или RADIO_JOB — подобрать следующую для «радио»)."""
        pending: list = []
        try:
            keep, job = self._tick(pending)
        finally:
            self._commit_events(pending)     # «дослушана» — после замка
        if not keep and not self.alive():
            self.spawn_prepare()             # 1.10.0: сеанс кончился сам — приготовить следующий старт
        return keep, job

    def _tick(self, pending: list) -> tuple[bool, dict | None]:
        t = self.clock()
        advance = False
        prefetch = None
        try:
            with self._lock(timeout=2.0):
                st = self.load()
                if not self._tracked(st) and self.alive():
                    # 1.5.1: играет наш mpv, которого нет в состоянии, — подхватить или остановить
                    if self._reconcile_locked(st, t):
                        st = self.load()
                now = st["now"]
                if self.alive():
                    # 1.6.1: установка вернула player.json без автопаузы, а mpv на ней стоит — по метке
                    self._restore_marked_pause(st)
                    reason = self._stop_reason(st, t)
                    if reason:
                        self.kill(fade=self.sleep_fade)
                        st["last"] = now or st["last"]
                        self._end_session(st, f"Остановила в {hhmm(t)}: {reason}.")
                        self.save(st)
                        self.log("auto stop", reason)
                        return False, None
                    ap, vp = st["auto_paused"], st["voice_pause"]
                    since = ap["at"] if st["paused_by"] == "auto" and ap else \
                        vp["at"] if st["paused_by"] == "voice" and vp else None
                    if since is not None:
                        limit = self.config()["duck_max_pause_h"]
                        if t - since >= limit * 3600:
                            # как music_stop: музыка, радио и его запас — всё; очередь остаётся
                            why = ("у хозяина играло своё" if st["paused_by"] == "auto" else
                                   "шёл голосовой разговор")
                            self.kill(fade=0.0)          # на паузе — гасить нечего
                            st["last"] = now or st["last"]
                            self._end_session(st, f"Остановила в {hhmm(t)}: "
                                                  f"{'автопауза' if st['paused_by'] == 'auto' else 'пауза на голосовой разговор'} "
                                                  f"длилась дольше {self._num(limit)} ч ({why}).")
                            self.save(st)
                            self.log("auto stop", "автопауза дольше предела" if why.startswith("у ")
                                     else "пауза на разговор дольше предела")
                            return False, None
                    self._recording_pause(st, t)
                    if now and not now.get("loop"):      # позиция — чтобы понять «дослушана»
                        pos = self._ipc_pos()
                        if pos is not None:
                            self._pos = {"started_at": now.get("started_at"), "pos": pos}
                    if st["paused_by"] in ("voice", "auto") or self.talk_active(st):
                        return True, dict(RADIO_JOB) if self._radio_need(st, t) else None
                    # загрузка заранее: первая в очереди и весь запас радио (его дорожки качаются
                    # при подборе; здесь — если файл пропал)
                    for i, e in enumerate(st["queue"]):
                        if (i == 0 or e.get("radio")) and not self._cached(e.get("id")) and \
                                t - float(e.get("prefetch_failed") or 0) > PREFETCH_RETRY:
                            prefetch = dict(e)
                            break
                    if prefetch is None and self._radio_need(st, t):
                        prefetch = dict(RADIO_JOB)
                    return True, prefetch
                # mpv не жив
                if now:
                    was_paused = bool(st["paused_by"])
                    pos = self._pos.get("pos") if self._pos.get("started_at") == now.get("started_at") else None
                    if not was_paused and (event := self._track_event(now, "ended", t, pos)):
                        pending.append({**event, "ctx": self.context_now(t, st)})
                    st["last"] = now
                    st["now"] = None
                    if st["paused_by"] in ("auto", "voice"):
                        self.log("auto pause" if st["paused_by"] == "auto" else "voice pause",
                                 "mpv завершился во время паузы — флаг снят")
                    st.update(paused_by=None, auto_paused=None, duck_hold=False, voice_paused=False,
                              voice_pause=None, voice_hold=False, voice_ducked=False)
                    self._pos = {}
                    self.log("ended", f"{display(now)}" + (" (mpv завершился сам)" if now.get("loop") else ""))
                if st["autoplay"] and (st["queue"] or st["radio"]):
                    reason = self._stop_reason(st, t)     # таймер сна действует и между дорожками
                    if reason:
                        self._end_session(st, f"Остановила в {hhmm(t)}: {reason}.")
                        self.save(st)
                        self.log("auto stop", reason)
                        return False, None
                    rec = self.recording()
                    if rec or self.talk_active(st):
                        # запись экрана или (1.6.0) голосовой разговор: следующая ждёт их конца, но
                        # не дольше RECORDING_WAIT_MAX (3 ч)
                        st["wait_since"] = st["wait_since"] or t
                        if t - float(st["wait_since"]) > RECORDING_WAIT_MAX:
                            self._end_session(st, f"Очередь остановилась в {hhmm(t)}: " +
                                              ("запись экрана шла слишком долго." if rec else
                                               "голосовой разговор шёл дольше трёх часов."))
                            self.save(st)
                            return False, None
                        self.save(st)
                        fill = (not rec and st["radio"] and self._similarity_trial()
                                and self._radio_ready(st) < RADIO_QUEUE_LOW_WATER
                                and t >= (st["radio_retry_at"] or 0))
                        return True, dict(RADIO_JOB) if fill else None
                    was_waiting = st["wait_since"] is not None
                    st["wait_since"] = None
                    if (not st["queue"] and st["radio"] and self._similarity_trial()
                            and (now or t >= (st["radio_retry_at"] or 0))):
                        self._take_ready_radio(st)
                    if st["queue"]:
                        if self.job_running():
                            self.save(st)
                            return True, None
                        advance = True
                    else:
                        # Радио продолжает подбор после временной нехватки подходящих треков.
                        if st["radio_wait"] is None or now or was_waiting:
                            st["radio_wait"] = st["radio_wait"] or t
                            self.save(st)
                        ready = t >= float(st["radio_retry_at"] or 0)
                        return True, (dict(RADIO_JOB) if ready else None)
                else:
                    # сеанс кончился (дорожка доиграла, mpv упал, очередь пуста): таймер сна — тоже.
                    # Радио, включённое в тишине (сеанса ещё не было), ждёт следующего запуска.
                    self._end_session(st, st["note"], radio_too=st["autoplay"])
                    self.save(st)
                    return False, None
                self.save(st)
                if advance and st["radio"]:
                    self._publish_locked(st)
        except Busy:
            return True, None
        if advance:
            self._commit_events(pending)
            pending.clear()
            ok, text = self.next(force=False, auto=True)
            if not ok:
                try:
                    with self._lock(timeout=5.0):
                        st = self.load()
                        if st["autoplay"] and self.talk_active(st):
                            # 1.6.0: пока проверяла и качала, начался голосовой разговор — сеанс
                            # идёт, следующая ждёт его конца (шаг сторожа выше)
                            self.log("auto skipped", "начался голосовой разговор — жду его конца")
                            return True, None
                        if st["autoplay"] and ((text == AUTO_CANCELLED and st["radio"]) or text == FILE_GONE):
                            # 1.4.0: запись ушла из запаса радио («не зашло», новый контекст) или
                            # её файл удалили, а музыку не останавливали — сеанс идёт: следующий
                            # шаг возьмёт следующую из очереди (скачает заново) или дождётся подбора
                            self.log("auto skipped", text)
                            return True, None
                        if st["autoplay"] and st["radio"]:
                            note = f"Радио ждёт. {clean(text, 240)}"
                            if st["note"] != note:
                                self.log("auto deferred", text)
                            st.update(note=note, radio_wait=st["radio_wait"] or t)
                            self.save(st)
                            return True, None
                        if not self.alive():     # между делом могли включить новую музыку
                            st.update(autoplay=False, session_at=None, sleep_at=None)
                            if st["radio"]:
                                self._radio_off(st)
                            if text != AUTO_CANCELLED:
                                st["note"] = f"Очередь остановилась в {hhmm(t)}: {text}"
                            self.save(st)
                except Busy:
                    pass
                self.log("queue stopped", text)
                return self.alive(), None
            return True, None
        return False, None

    def _recording_pause(self, st: dict, t: float) -> None:
        """Под замком: пауза на время записи экрана и продолжение после неё."""
        rec = self.recording()
        try:
            paused = bool(self.ipc("get_property", "pause", timeout=1.0))
        except IpcError:
            return
        if rec and not paused:
            try:
                self.ipc("set_property", "pause", True, timeout=1.0)
                st.update(paused_by="recording", note=f"Пауза с {hhmm(t)}: идёт запись экрана.")
                self.save(st)
                self.log("pause", "запись экрана")
            except IpcError:
                pass
        elif not rec and paused and st.get("paused_by") == "recording":
            if st["now"] and not st["voice_hold"] and self.talk_active(st):
                # 1.6.0: запись кончилась, а идёт голосовой разговор — это пауза на разговор,
                # продолжу, когда он кончится
                mi = self.voice_mode(st)
                st.update(paused_by="voice", voice_paused=True, note=None, voice_pause={
                    "at": t, "track": st["now"].get("started_at"), "mode": mi["mode"], "src": mi["src"],
                    "source": mi["source"]})
                self.save(st)
                self.log("voice pause", "запись экрана кончилась, идёт голосовой разговор")
                return
            inputs = self.sink_inputs()
            if inputs is None:
                return                       # pactl не ответил — попробую на следующем шаге
            if self.foreign_audio(inputs):
                if self.config()["duck"] and st["now"]:
                    # 1.5.0: это та же автопауза — продолжу сама, когда его звук стихнет
                    st.update(paused_by="auto", auto_paused={
                        "reason": "после записи экрана у хозяина играет своё", "at": t,
                        "track": st["now"].get("started_at")})
                    self.save(st)
                    self.log("auto pause", "запись экрана кончилась, у хозяина играет своё")
                    return
                st.update(paused_by="heather",
                          note=f"Запись экрана кончилась ({hhmm(t)}), но хозяин слушает своё — оставила на паузе.")
                self.save(st)
                return
            try:
                self.ipc("set_property", "pause", False, timeout=1.0)
                st.update(paused_by=None, note=None)
                self.save(st)
                self.log("resume", "запись экрана закончилась")
            except IpcError:
                pass

    def prefetch(self, entry: dict) -> None:
        try:
            track = self.fetch(entry)
            self._verify_queued_radio(entry, track)
            upd = {"id": track["id"], "artist": track.get("artist"), "found": track.get("found") or track["title"],
                   **{k: track[k] for k in ("duration", *RECORDING_FIELDS) if track.get(k)}}
            if entry.get("radio"):
                upd.pop("artist")          # у радио-дорожки исполнитель уже определён подбором
            if not self._cached(track.get("id")):
                # 1.10.0: скачалось, но кэш файл не узнаёт — не качать его по кругу каждые 3 с
                upd["prefetch_failed"] = self.clock()
            ok = True
        except MusicError as e:
            upd = {"prefetch_failed": self.clock()}
            ok = False
            self.log("prefetch failed", f"{clean(entry.get('title'), 80)}: {e}")
        try:
            with self._lock(timeout=10.0):
                st = self.load()
                if not ok and entry.get("radio"):
                    # дорожка запаса радио не качается — убрать, радио подберёт другую
                    self._radio_drop(st, lambda e: e.get("uid") == entry.get("uid"))
                for e in st["queue"]:
                    if e.get("uid") == entry.get("uid"):
                        e.update({k: v for k, v in upd.items() if v is not None})
                if ok and st["radio"] and not entry.get("radio"):
                    self._radio_tidy(st)   # у ручной стал известен исполнитель — сверить запас
                self.save(st)
        except Busy:
            pass
        if ok:
            self.log("prefetch", clean(entry.get("title"), 120))

    # ------------------------------------------------------------ «радио»
    @staticmethod
    def _youtube_recording_metadata(info: dict) -> dict:
        return {key: clean(info[field], limit) if isinstance(info.get(field), str) else ""
                for key, field, limit in (("found", "title", 200), ("media_credit", "artist", 100),
                                          ("media_track", "track", 200))}

    def _youtube_recording(self, vid: str) -> dict:
        cmd = ["nice", "-n", "19", "yt-dlp", "--ignore-config", "--no-cache-dir", "--no-cookies",
               "--no-cookies-from-browser", "--no-playlist", "--skip-download", "--no-warnings",
               "--socket-timeout", "6", "--retries", "0", "--extractor-retries", "0",
               "--print", "%(.{id,title,artist,track,duration,live_status})j",
               "--", f"https://www.youtube.com/watch?v={vid}"]
        try:
            self._yt_before()
        except MusicError:
            return {}
        rc, out, err = self._yt_run(cmd, 9)
        try:
            info = json.loads(out) if rc == 0 else None
        except ValueError:
            info = None
        ok = (isinstance(info, dict) and info.get("id") == vid
              and info.get("live_status") not in ("is_live", "is_upcoming", "post_live"))
        self._yt_after(err, ok=ok)
        return ({"id": vid, "duration": info.get("duration"), **self._youtube_recording_metadata(info)}
                if ok else {})

    def search(self, query: str, *, max_results: int = SEARCH_RESULTS) -> list[dict]:
        """Поиск YouTube без загрузки: yt-dlp --flat-playlist → [{id, title, duration, artist,
        channel, categories, artist_meta}] (1.6.2: канал и метаданные — для «похоже на музыку»;
        в плоской выдаче категорий обычно нет, тогда список пуст).
        Пустая выдача — пустой список; сбой yt-dlp (403 и т. п.) — MusicError без ссылок."""
        q = clean(query, 150)
        if not q:
            return []
        cmd = ["nice", "-n", "19", "yt-dlp", "--ignore-config", "--no-cache-dir", "--no-cookies",
               "--no-cookies-from-browser", "--flat-playlist", "--dump-single-json", "--no-warnings",
               "--socket-timeout", "20", "--", f"ytsearch{max_results}:{q}"]
        self._dirs()
        self._yt_before()                    # 1.9.0: перерыв или пауза между обращениями
        rc, out, err = self._yt_run(cmd, SEARCH_TIMEOUT)
        try:
            data = json.loads(out) if out.strip() else None
        except ValueError:
            data = None
        entries = data.get("entries") if isinstance(data, dict) else None
        self._yt_after(err, ok=isinstance(entries, list))
        if not isinstance(entries, list):
            if rc == 124:
                raise MusicError("поиск yt-dlp не уложился в минуту")
            errs = [ln for ln in err.splitlines() if "ERROR" in ln] or err.splitlines()[-1:]
            if rc != 0:
                raise MusicError("yt-dlp: " + (clean(errs[-1], 200) if errs else f"код {rc}"))
            return []
        res = []
        for e in entries:
            if not isinstance(e, dict) or not ID_RE.match(str(e.get("id") or "")):
                continue
            if e.get("live_status") in ("is_live", "is_upcoming", "post_live"):
                continue
            cats = e.get("categories")
            meta = e.get("artist") or e.get("creator")
            if isinstance(meta, list):
                meta = meta[0] if meta else ""
            res.append({"id": e["id"], "title": clean(e.get("title"), 200),
                        "duration": e.get("duration"), "artist": guess_artist(e),
                        "channel": clean(e.get("channel") or e.get("uploader"), 100),
                        "categories": [clean(x, 40) for x in cats[:10]] if isinstance(cats, list) else [],
                        "artist_meta": clean(meta, 100) if isinstance(meta, str) else ""})
        return res

    def _radio_refusal(self, force: bool = False, *, background: bool = False) -> tuple[str, str] | None:
        """Перед каждой подгрузкой: запись экрана и чужой звук. → (вид, причина) или None.
        force (music_next с force=true по прямой просьбе хозяина) снимает только чужой звук."""
        if self.recording():
            return "recording", "идёт запись экрана"
        if self._prep or background:
            return None                  # пополнение стартового запаса ничего не играет
        if not force and self.talk_active():
            return "voice", "идёт голосовой разговор — подберу после него"
        inputs = self.sink_inputs()
        if inputs is None:
            return "pactl", "pactl не ответил — вслепую не подгружаю"
        if force:
            return None
        busy = list(dict.fromkeys(self.foreign_audio(inputs)))
        if busy:
            return "foreign", "хозяин слушает своё: " + "; ".join(busy[:3])
        return None

    def _radio_failed(self, epoch: int, kind: str, why: str, *, request: int | None = None) -> None:
        """Отложить подбор после ошибки или пока идёт запись, разговор или чужой звук."""
        if self._prep:
            return                       # пополнение стартового запаса — не сбой радио
        t = self.clock()
        try:
            with self._lock(timeout=10.0):
                st = self.load()
                if st["radio_epoch"] != epoch or not st["radio"]:
                    return
                st["radio_retry_at"] = t + RADIO_RETRY
                if kind == "foreign" and not self.alive():
                    st.update(note=f"Радио ждёт: {clean(why, 200)}.", radio_wait=st["radio_wait"] or t)
                if kind not in ("recording", "foreign", "voice"):     # voice (1.6.0) — просто подождать
                    st["radio_fails"] += 1 if kind != "hard" else RADIO_FAIL_MAX
                    st["note"] = f"Радио не нашло следующую ({hhmm(t)}): {clean(why, 240)}"
                    if st["radio_fails"] >= RADIO_FAIL_MAX:
                        trial = self._similarity_trial()
                        st["radio_retry_at"] = t + (RADIO_TRIAL_RETRY_LONG if trial else RADIO_RETRY_LONG)
                    if kind == "error" and self._similarity_trial() and self._radio_ready(st) < RADIO_QUEUE_LOW_WATER:
                        st["radio_retry_at"] = t + RADIO_LOW_RETRY
                if kind == "error" and request is not None and st["radio_request"] != request:
                    st["radio_retry_at"] = None   # после запуска поиска уже нажали «Дальше»
                self.save(st)
        except Busy:
            pass
        self.log("radio failed", f"{kind}: {why}")

    def _radio_epoch_alive(self, epoch: int, manual: bool = False) -> bool:
        if self._prep:
            return True                  # пополнение стартового запаса от сеанса не зависит
        st = self.load()
        return st["radio"] and (manual or st["autoplay"]) and st["radio_epoch"] == epoch

    def radio_fill(self) -> bool:
        """Работа сторожа в фоновом потоке: подобрать, скачать и поставить в очередь одну
        дорожку запаса «радио». → True, если в очереди появилась дорожка (или запас уже полон)."""
        return self._radio_pick_safe()[0]

    def _refill_radio(self) -> None:
        """Во время сеанса сразу продолжать успешное пополнение до целевого запаса."""
        for _ in range(RADIO_BUFFER_MAX + RADIO_READY_RESERVE):
            if not self.radio_fill() or not self._similarity_trial():
                return
            st = self.load()
            if not self._radio_need(st, self.clock()):
                return
            head = st["queue"][0] if st["queue"] else None
            if head and not head.get("radio") and not self._cached(head.get("id")):
                return                   # сторож сначала загрузит ручной заказ

    def _radio_pick_safe(self, manual: bool = False, force: bool = False) -> tuple[bool, str]:
        try:
            return self._radio_pick(manual, force)
        except Exception as e:  # noqa: BLE001 — поток сторожа (и ⏭) не должен умирать молча
            self.log("radio error", f"{type(e).__name__}: {e}")
            why = f"сбой в модуле: {type(e).__name__}"
            try:
                epoch = self.load()["radio_epoch"]
            except Exception:  # noqa: BLE001
                return False, why
            self._radio_failed(epoch, "error", why)
            return False, why

    def _radio_pick(self, manual: bool = False, force: bool = False) -> tuple[bool, str]:
        """Подбор одной дорожки, строго по одному (замок state/radio.lock). Сторож
        (manual=False) не ждёт: если подбирает ⏭ — просто выходит. ⏭ при пустом запасе
        (manual=True) ждёт идущий подбор сторожа не дольше RADIO_PICK_WAIT и берёт его дорожку,
        если она успела. → (в очереди есть дорожка, причина неудачи)."""
        self._dirs()
        fd = os.open(self.f_radio, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
        try:
            if not self._flock_for(fd, RADIO_PICK_WAIT if manual else 0.0):
                return False, "подбор уже идёт"
            return self._radio_pick_locked(manual, force)
        finally:
            os.close(fd)                 # закрытие отпускает flock

    def _radio_pick_locked(self, manual: bool, force: bool) -> tuple[bool, str]:
        """Подобрать один отдельный трек. Правило недели действует во всех источниках."""
        t = self.clock()
        with self._lock(timeout=10.0):
            st = self.load()
            prep = self._prep
            trial = self._similarity_trial()
            if prep and self.alive():
                return False, "музыка играет — запас радио пополняется сам"
            if not prep and not (st["radio"] and (manual or st["autoplay"])):
                return False, "радио выключено"
            if trial and not prep and self._radio_tidy(st):
                self.save(st)
            ready_count = self._radio_ready(st) if trial else 0
            if (trial and not (prep or manual) and ready_count < RADIO_QUEUE_LOW_WATER
                    and self.load_starters() and self._take_ready_radio(st, reserve_only=bool(st["queue"]))):
                self._publish_locked(st)
                return True, ""
            reserve = not (manual or prep) and self._needs_ready_reserve(st)
            if not prep and ((manual and st["queue"]) or (self._radio_buffer_full(st["queue"]) and not reserve)):
                return True, ""          # запас полон (или, пока ждали, очередь пополнилась)
            epoch, request = st["radio_epoch"], st["radio_request"]
            current = st["now"] if (st["now"] and self.alive()) else None
            queue, radio_n, triple = list(st["queue"]), st["radio_n"], list(st["radio_triple"])
            fails = st["radio_fails"]
            seek_fresh = trial and not (prep or manual) and (reserve or ready_count < RADIO_QUEUE_BEFORE_RESERVE)
            starters = self.load_starters() if trial or prep else []
            if prep:                     # разнообразие и дубли — относительно уже готовых
                queue, radio_n, triple, fails = starters, 0, [], 0
        ref = self._radio_refusal(force, background=trial and not manual)
        if ref:
            self._radio_failed(epoch, *ref, request=request)
            return False, ref[1]
        self.ensure_radio_defaults()
        taste = self.load_taste()
        history = self.load_history()
        context = self.context_now(t)
        event = self._track_event(current, "next", t, self._ipc_pos()) if manual and current else None
        pf = self._radio_preferences(taste, history, t, context, event)
        titles, explore_max = self.title_rules()             # 1.5.1: без безликих подборок
        # разнообразие — по реальной последовательности: история с текущей, очередь по порядку
        # (ручные записи тоже), потом кандидатка
        ctx = radio.Context(taste, history, queue, t,
                            radio_n=radio_n, triple_liked=triple, current=current, prefs=pf,
                            titles=titles, explore_max_seconds=explore_max, log=self.filter_log,
                            compilation_keys=self.compilation_keys(), singles=True, avoid_artist_cycles=trial)
        if prep:                         # готовые — от разных исполнителей: тех, кто уже есть, не искать
            ctx.blocked |= {e.get("artist_key") or radio.artist_key(e.get("artist")) for e in queue} - {""}
        else:
            # У резерва нет порядка исполнения. Он участвует в проверке дублей и балансе запаса.
            ctx.recent_ids.update(e["id"] for e in starters)
            for entry in starters:
                ctx.recent_keys.update(radio._entry_keys(entry))
            if reserve:
                keys = [radio.artist_key(e.get("artist")) for e in starters]
                stock = [*keys, *(radio.artist_key(e.get("artist")) for e in queue if e.get("radio"))]
                counts = Counter(map(radio.rotation_key, stock))
                ctx.blocked.update(key for key, count in counts.items() if count >= RADIO_RESERVE_PER_ARTIST)
                ctx.queued_artists.update(keys)
        if not ctx.liked:
            why = "в taste.json нет понравившихся исполнителей без «не зашло»"
            self._radio_failed(epoch, "hard", why, request=request)
            return False, why
        vstate = self.load_veins()
        errors: list[str] = []
        cancelled = "радио выключили, музыку остановили или сменился контекст"
        fb_first = fails >= RADIO_FAIL_MAX
        phases = ["fallback", "catalog", "veins", "expand"] if fb_first else \
            ["catalog", "veins", "expand", "fallback"]
        offline = bool(self.yt_blocked())
        quick = (manual or current is None) and not prep
        catalog_config = self._json_cached(self.f_config) or {}
        prefer_catalog = ctx.slot_kind() == "liked" and not (offline or quick)
        if prefer_catalog:
            phases.insert(phases.index("expand") + 1, "catalog_reserve")
        phases = ["library", "catalog", "fallback"] if offline else \
            ["library", *phases] if quick or fb_first else [*phases, "library"]
        if quick:
            phases = ["starter", *phases]      # готовая с прошлого раза — раньше всего
        explore = True
        related_when_low = False
        if trial:
            radio_plays = [e for e in history if e.get("kind") in ("liked", "explore")]
            upcoming = [e for e in queue if e.get("radio")]
            recent = [*(e["kind"] for e in radio_plays[-RADIO_EXPLORE_GAP:]), *(e["radio"] for e in upcoming)]
            explore = ("explore" not in recent[-RADIO_EXPLORE_GAP:] or (fb_first and ready_count < 2))
            related_when_low = (ready_count < RADIO_QUEUE_BEFORE_RESERVE and not reserve
                                and recent[-2:].count("explore") < 2)
            use_labs = catalog_config.get("radio_listenbrainz") is not False and \
                os.environ.get("HEATHER_MUSIC_LISTENBRAINZ") != "0"
            providers = [name for name in recommendations.SIMILARITY_PROVIDERS if name != "labs" or use_labs]
            if ctx.radio_n % 2:
                providers.reverse()
            familiar = ["familiar_library", "fallback", "discography", "artist"]
            if offline:
                familiar.remove("artist")
            phases = ([*providers, *familiar] if explore and ready_count >= RADIO_QUEUE_LOW_WATER
                      else [*familiar, *providers])
            phases.extend(("library", "catalog"))
            if explore or related_when_low:
                phases.append("related")
            if seek_fresh:
                phases.extend(("soundtrack", "discography_more"))
                if not offline:
                    phases.append("artist_more")
            if (not (prep or manual or reserve) and ready_count >= RADIO_COURAGE_READY and use_labs
                    and self._courage_due(radio_plays, [*queue, *starters], t)):
                phases.insert(0, "courage")
            prefer_catalog = False       # обычный каталог здесь уже запасной, после обоих поставщиков
        unavailable = {vid: until for vid, until in (read_json(self.f_radio_unavailable) or {}).items()
                       if self._num_ok(until) and until > t}
        lib_note = ""
        veins_ran_out = False          # жилы кончились сами (а не оборвались на сбоях загрузки)
        expand_ran_out = False         # 1.6.5: и расширение тоже (или расширять было нечего)
        fb_note = ""                   # почему не сработал запасной план
        stop: dict = {}                # поиск между жилами прерван: радио выключили или запись экрана

        def check_search() -> None:
            # Перед обращением проверяем, не выключили ли радио и не началась ли запись экрана.
            if not stop:
                if not self._radio_epoch_alive(epoch, manual):
                    stop["why"] = ("cancel", cancelled)
                elif self.recording():
                    stop["why"] = ("recording", "идёт запись экрана")
            if stop:
                raise radio.SearchInterrupted()

        def search(q: str, *, reuse: bool = False) -> list[dict]:
            check_search()
            if not reuse:
                return self.search(q)
            cached = self._artist_results.get(q)
            if cached and cached[0] > self.clock():
                return cached[1]
            results = self.search(q, max_results=RADIO_ARTIST_SEARCH_RESULTS)
            self._artist_results.pop(q, None)
            self._artist_results[q] = (self.clock() + (1800 if results else 300), results)
            if len(self._artist_results) > 64:
                del self._artist_results[next(iter(self._artist_results))]
            return results

        def check_advice() -> bool:
            check_search()
            return self._radio_ready(self.load()) >= RADIO_QUEUE_LOW_WATER

        advice = check_advice if (trial and not (quick or prep) and ready_count >= RADIO_QUEUE_LOW_WATER
                                  and catalog_config.get("radio_claude_catalog_matching") is not False) else None

        def favorite_single(c: dict, *, require_credit: bool = False) -> bool:
            key = c["artist_key"]
            channel, _ = radio.channel_info(c.get("channel"))
            has_artist = channel == key if require_credit else radio.artist_evidence(c, key)
            return (has_artist or radio.artist_key(c.get("artist_meta")) == key) and not pf.radio_rejected(c)

        def published_single(c: dict) -> bool:
            return (favorite_single(c, require_credit=True) and recommendations.studio_upload(c["title"])
                    and pf.radio_feedback(c) >= 0)

        if not (quick or offline or fb_first):
            phases = ctx.rotate_phases(phases)
        for phase in phases:
            if phase in recommendations.SIMILARITY_PROVIDERS:
                gen = self._similarity_candidates(ctx, search, phase, soundcloud_only=bool(self.yt_blocked()),
                                                  unavailable=unavailable, explore=explore, advice=advice)
                limit = RADIO_ATTEMPTS
            elif phase in ("discography", "discography_more"):
                gen = self._discography_candidates(ctx, search, soundcloud_only=bool(self.yt_blocked()),
                                                    unavailable=unavailable, advice=advice,
                                                    expanded=phase == "discography_more")
                limit = RADIO_ATTEMPTS
            elif phase == "related":
                gen = self._related_candidates(ctx, search, soundcloud_only=bool(self.yt_blocked()),
                                                unavailable=unavailable, advice=advice)
                limit = RADIO_ATTEMPTS
            elif phase == "soundtrack":
                gen = self._soundtrack_candidates(ctx, search, soundcloud_only=bool(self.yt_blocked()),
                                                  unavailable=unavailable, advice=advice)
                limit = RADIO_ATTEMPTS
            elif phase == "courage":
                gen = self._courage_candidates(ctx, search, soundcloud_only=bool(self.yt_blocked()),
                                                unavailable=unavailable)
                limit = 1
            elif phase in ("catalog", "catalog_reserve"):
                preferred = phase == "catalog" if prefer_catalog else None
                gen = self._catalog_candidates(ctx, search, soundcloud_only=bool(self.yt_blocked()),
                                               preferred=preferred, explore=explore, advice=advice)
                limit = RADIO_ATTEMPTS
            elif phase == "artist":
                veins = ctx.favorite_single_veins(vstate)
                gen = ctx.vein_candidates(lambda q: search(q, reuse=True), vstate, errors=errors,
                                          veins=veins, accept=favorite_single)
                limit = RADIO_ATTEMPTS
            elif phase == "artist_more":
                veins = ctx.favorite_single_veins(vstate, expanded=True)
                gen = ctx.vein_candidates(lambda q: search(q, reuse=True), vstate, max_veins=2,
                                          errors=errors, veins=veins, accept=published_single)
                limit = RADIO_ATTEMPTS
            elif phase == "starter":
                cands = [c for c in self._starter_candidates(ctx)
                         if not trial or c.get("recording_mbid") or c.get("catalog_id")]
                if not cands:
                    continue
                limit = len(cands)
                gen = iter(cands)
            elif phase in ("fallback", "library", "familiar_library"):
                if phase == "familiar_library":
                    cands = self._library_candidates(ctx, familiar_only=True)
                    if not cands:
                        continue
                elif phase == "library":
                    cands = self._library_candidates(ctx, verified_only=True) if trial else self._library_candidates(ctx)
                    if not cands:
                        lib_note = "библиотека на диске: нет подходящих треков по правилу недели"
                        continue
                else:
                    if not (trial or manual or offline or fb_first or fails + 1 >= RADIO_FAIL_MAX
                            or (veins_ran_out and expand_ran_out)):
                        continue
                    cands = ctx.fallback()
                    if trial:
                        files = self._cached_files({c["id"] for c in cands if c.get("id")})
                        cands = [c for c in cands if c.get("id") in files
                                 and radio.single_track(c["title"], self._entry_duration(c))]
                    if not cands:
                        fb_note = (f"запасной план: нет лайков хозяина, которые не играли "
                                   f"{radio.FALLBACK_SECONDS // 86400} суток и проходят правила")
                        continue
                limit = FALLBACK_ATTEMPTS
                gen = iter(sorted(cands, key=ctx.vein_pressure))
            elif phase == "expand":
                # 1.6.5: только если основные жилы кончились сами (сбои загрузки — не нехватка)
                if not veins_ran_out:
                    continue
                gen = ctx.expand_candidates(search, vstate, errors=errors)
                limit = RADIO_ATTEMPTS
            else:
                gen = ctx.vein_candidates(search, vstate, last_query=vstate.get("last_query"),
                                          errors=errors)
                limit = RADIO_ATTEMPTS
            attempts = 0
            ran_out = True
            for c in gen:
                if trial and phase != "courage":
                    familiar_track = pf.radio_familiar(c)
                    positive_anchor = (phase in ("soundtrack", "discography_more", "artist_more")
                                       and pf.radio_artist(c.get("seed_artist") or c["artist_key"]) > 0
                                       and pf.radio_feedback(c) >= 0)
                    if pf.radio_rejected(c) or not (explore or familiar_track or
                                                   positive_anchor or (phase == "related" and related_when_low)):
                        continue
                    c = {**c, "kind": "liked" if familiar_track else "explore"}
                vid = c.get("id")
                if vid in unavailable and not self._cached(vid):
                    continue
                if genre := pf.radio_avoided_genre(c):
                    self.log("radio genre", f"пропустила «{display(c)}»: {genre}")
                    continue
                if not self._radio_epoch_alive(epoch, manual):
                    return False, cancelled
                ref = self._radio_refusal(force, background=trial and not manual)
                if ref:
                    self._radio_failed(epoch, *ref, request=request)
                    return False, ref[1]
                try:
                    timeout = QUICK_DOWNLOAD_TIMEOUT if quick else None
                    if phase in ("discography", "discography_more", "courage") and c.get("soundcloud_only"):
                        timeout = RADIO_SC_PROBE_TIMEOUT
                    track = self.fetch(c, timeout=timeout)
                except MusicError as e:
                    if vid and UNAVAILABLE_VIDEO.search(str(e)):
                        unavailable[vid] = self.clock() + UNAVAILABLE_TTL
                        try:
                            write_json(self.f_radio_unavailable, dict(sorted(unavailable.items(), key=lambda p: p[1])[-512:]))
                        except OSError as err:
                            self.log("radio unavailable", f"не удалось сохранить список: {type(err).__name__}")
                    attempts += 1
                    errors.append(f"«{clean(c['title'], 60)}»: {clean(e, 120)}")
                    self.log("radio download failed", f"{clean(c['title'], 80)}: {e}")
                    if attempts >= limit:
                        ran_out = False
                        break
                    continue                           # 403 или пусто — следующий кандидат
                if not self._radio_verified(ctx, c, track):
                    attempts += 1
                    errors.append(f"«{clean(track.get('title'), 60)}» не прошла проверку записи")
                    if attempts >= limit:
                        ran_out = False
                        break
                    continue
                commit_phase = {"catalog_reserve": "catalog", "familiar_library": "library",
                                "discography_more": "discography"}.get(phase, phase)
                res = self._radio_commit(c, track, ctx, epoch, manual, commit_phase, fb_first, fails, t,
                                         reserve=reserve)
                if res is not None:
                    if hasattr(gen, "close"):
                        gen.close()
                    return res
                # не прошла проверку очереди (повтор, разнообразие, очередь изменилась) — следующая
                attempts += 1
                errors.append(f"«{clean(c['title'], 60)}» не прошла проверку очереди")
                if attempts >= limit:
                    ran_out = False
                    break
            if phase in ("catalog", "catalog_reserve", "discography", "discography_more", "related", "courage", "soundtrack",
                         "veins", "expand", "artist", "artist_more") \
                    or phase in recommendations.SIMILARITY_PROVIDERS:
                if phase == "veins":
                    veins_ran_out = ran_out
                elif phase == "expand":
                    expand_ran_out = ran_out
                if hasattr(gen, "close"):
                    gen.close()
                if stop:
                    # честно пустые до прерывания жилы закрываются, last_query запоминается,
                    # недослушанная (stopped) не закрывается
                    kind, why = stop["why"]
                    self._veins_after_pick(ctx, f"Жилы радио {hhmm(t)}: подбор прерван ({why})", t)
                    if kind == "cancel":
                        return False, why
                    self._radio_failed(epoch, kind, why, request=request)
                    return False, why
            elif phase == "starter":
                pass
            elif phase == "fallback":
                fb_note = fb_note or "запасной план: лайки хозяина не скачались"
            elif phase == "library":
                lib_note = lib_note or "библиотека на диске: дорожки не подошли"
        why = "; ".join(errors[-3:]) or "ничего подходящего в выдаче (дизлайки, повторы за неделю, длина, разнообразие)"
        rej = ctx.rejected_text()
        if rej:
            # 1.5.1: фильтр не ослабляется молча — причина видна в music_status
            # 1.6.2: «не ослабляю» — первым, чтобы не отрезалось вместе с длинным списком причин
            why = f"фильтр не ослабляю, {rej}" + (f"; {errors[-1]}" if errors else "")
        empty = [r for r in ctx.vein_report if r.get("state") == "empty"]
        if veins_ran_out and not ctx.vein_report:
            # ни одного поиска: все жилы закрыты до срока (или их нет совсем) — честно, почему
            closed = sorted(vstate["veins"].values(), key=lambda v: -v["at"])
            if closed:
                why = (f"все жилы закрыты до {hhmm(min(v['until'] for v in closed))}, последняя — "
                       f"«{closed[0]['label']}»: {closed[0]['why']}")
            else:
                why = "жил нет: любимых не пускают правила разнообразия, меток в лайках нет"
            if errors:
                why += f"; {errors[-1]}"
        elif empty and len(empty) == len(ctx.vein_report):
            why = f"жилы кончились ({len(empty)} пустых); " + why
        if fb_note:
            why = f"{why}; {fb_note}"
        if lib_note:
            why = f"{why}; {lib_note}"
        if offline:
            why = f"YouTube на перерыве до {hhmm(self.yt_blocked() or t)}; {why}"
        if prep:
            return False, why
        self._veins_after_pick(ctx, f"Жилы радио {hhmm(t)}: не нашла следующую", t)
        self._radio_failed(epoch, "error", why, request=request)
        if trial or (veins_ran_out and (expand_ran_out or not ctx.vein_report)):
            # Известить Хизер о нехватке, когда источники исчерпаны.
            self._radio_empty_notice(why, t)
        return False, why

    def _catalog_candidates(self, ctx: radio.Context, search, *, soundcloud_only: bool = False,
                            preferred: bool | None = None, explore: bool = True, advice=None):
        """Пополнять один набор за подбор, затем ранжировать общий кэш всех активных ориентиров."""
        raw = self._json_cached(self.f_config) or {}
        if raw.get("radio_listenbrainz") is False or os.environ.get("HEATHER_MUSIC_LISTENBRAINZ") == "0":
            return
        liked = {}
        for track in sorted(ctx.likes, key=lambda e: -(radio.signal_time(e) or 0)):
            artist, title = clean(track.get("artist"), 100), clean(track.get("title"), 150)
            key = radio.artist_key(artist)
            if key in ctx.liked and title and radio.single_title(title) and not ctx.disliked_track(track):
                liked.setdefault(key, {})
                liked[key].setdefault(radio._track_key(title, artist), (artist, title))
        seeds, anchors, alternates = {}, {}, {}
        for key in sorted(liked, key=lambda k: (ctx.vein_pressure({"key": k}),
                                                -ctx.prefs.radio_artist(k) if ctx.prefs else 0))[:5]:
            for i, (title_key, value) in enumerate(list(liked[key].items())[:2]):
                pool = f"artist:{key}:{title_key}"
                (seeds if i == 0 else alternates)[pool] = value
                anchors[pool] = key
        generic = {"tag:" + ",".join(tags): tags for tags in CATALOG_TAGS}
        cache = read_json(self.f_catalog) or {}
        stored = {k: v for k, v in cache["pools"].items() if isinstance(v, dict)} \
            if isinstance(cache.get("pools"), dict) else {}
        seeds = ({**seeds, **generic} if any(pool.get("tracks") for pool in stored.values())
                 else {**generic, **seeds})
        seeds.update(alternates)
        pools = {k: stored[k] for k in seeds if k in stored}
        misses = {k: v for k, v in (cache.get("misses") or {}).items()
                  if self._num_ok(v) and v > ctx.now} if isinstance(cache.get("misses"), dict) else {}
        refresh_at = cache.get("refresh_at")
        if preferred is not False and (not self._num_ok(refresh_at) or refresh_at <= ctx.now):
            refreshed = {anchors[k] for k, pool in pools.items() if k in anchors and pool.get("tracks")
                         and self._num_ok(pool.get("until")) and pool["until"] > ctx.now}
            for key, values in seeds.items():
                until = pools.get(key, {}).get("until")
                if anchors.get(key) in refreshed or (self._num_ok(until) and until > ctx.now):
                    continue
                try:
                    tracks = (recommendations.tagged_recordings(self.catalog_request, values)
                              if key.startswith("tag:") else
                              recommendations.similar_artist_recordings(self.catalog_request, *values))
                except (OSError, ValueError) as e:
                    self.log("radio catalog", f"ListenBrainz временно недоступен ({type(e).__name__})")
                    pools[key] = {**pools.get(key, {}), "until": ctx.now + CATALOG_RETRY}
                    refresh_at = ctx.now + CATALOG_RETRY
                else:
                    pools[key] = {"tracks": tracks, "until": ctx.now + CATALOG_TTL}
                    refresh_at = ctx.now + 2
                break
        source = "sc" if soundcloud_only else "yt"
        trial = raw.get("radio_similarity_trial") is True
        candidates = self._rank_catalog(ctx, pools, anchors, misses, source, "listenbrainz",
                                        cautious=trial, explore=explore)
        if preferred is not None:
            candidates = [c for c in candidates if (ctx.prefs.radio_feedback(c) >= QUEUE_PROMOTION) == preferred]
        try:
            lookups = CATALOG_TRIAL_LOOKUPS if trial else RADIO_ATTEMPTS
            yield from self._catalog_media(ctx, candidates, search, source, misses, lookups=lookups, advice=advice)
        finally:
            try:
                retained = {k: v for k, v in stored.items() if k not in pools}
                retained.update(pools)
                write_json(self.f_catalog, {**cache, "pools": dict(list(retained.items())[-48:]),
                                            "misses": misses, "refresh_at": refresh_at})
            except OSError:
                pass

    @staticmethod
    def _courage_due(plays: list[dict], pending: list[dict], now: float) -> bool:
        if len(plays) < RADIO_COURAGE_GAP or any(e.get("vein") == "courage" for e in pending):
            return False
        last = next((e for e in reversed(plays) if e.get("vein") == "courage"), None)
        return (not any(e.get("vein") == "courage" for e in plays[-RADIO_COURAGE_GAP:])
                and (last is None or now - last["t"] >= RADIO_COURAGE_INTERVAL))

    def _courage_candidates(self, ctx: radio.Context, search, *, soundcloud_only: bool, unavailable: dict):
        cache = read_json(self.f_catalog) or {}
        pool = cache.get("courage")
        pool = pool if isinstance(pool, dict) else {}
        until = pool.get("until")
        if not self._num_ok(until) or until <= ctx.now:
            count = sum(e.get("kind") in ("liked", "explore") for e in ctx.history)
            step = pool.get("step")
            step = step if type(step) is int else count // RADIO_COURAGE_GAP
            tags = RADIO_COURAGE_TAGS[step % len(RADIO_COURAGE_TAGS)]
            try:
                tracks = recommendations.tagged_recordings(self.catalog_request, tags)
            except (OSError, ValueError) as error:
                self.log("radio catalog", f"жила смелости: {type(error).__name__}")
                tracks = []
            tracks = [{**row, "tags": list(dict.fromkeys([*tags, *(row.get("tags") or [])]))} for row in tracks]
            pool = {"tracks": tracks, "step": step + 1, "until": ctx.now + CATALOG_RETRY}
        source = "sc" if soundcloud_only else "yt"
        raw = cache.get("misses")
        misses = {k: v for k, v in raw.items() if self._num_ok(v) and v > ctx.now} if isinstance(raw, dict) else {}
        candidates = self._rank_catalog(ctx, {"courage": pool}, {}, misses, source, "courage")
        candidates = [{**c, "kind": "explore"} for c in candidates if c["artist_key"] not in ctx.taste_artists
                      and not ctx.played_within(c["artist_key"], radio.FALLBACK_SECONDS)]
        try:
            yield from self._catalog_media(ctx, candidates, search, source, misses, unavailable, lookups=2)
        finally:
            try:
                write_json(self.f_catalog, {**cache, "courage": pool, "misses": misses})
            except OSError:
                pass

    def _discography_candidates(self, ctx: radio.Context, search, *, soundcloud_only: bool, unavailable: dict,
                                advice=None, expanded: bool = False):
        """Готовить отдельные записи знакомых исполнителей из проверенного каталога."""
        cache = read_json(self.f_catalog) or {}
        stored = {k: v for k, v in cache["pools"].items() if isinstance(v, dict)} \
            if isinstance(cache.get("pools"), dict) else {}
        seeds = {}
        signals = (s for s in ctx.prefs.sigs if s["kind"] in ("like", "finish"))
        for s in sorted(signals, key=lambda s: (ctx.vein_pressure(s["entry"]), not bool(s["entry"].get("catalog_id")),
                                               s["kind"] != "like", -s["t"])):
            artist, title, key = s["name"], clean(s["entry"].get("title"), 200), s["key"]
            entry = s["entry"]
            score = ctx.prefs.radio_artist(key)
            positive_like = expanded and s["kind"] == "like" and score > 0
            if (not title or not radio.single_title(title) or ctx.titles.match(title, soft=True, catalogued=True)
                    or not ctx.can_play(key) or ctx.is_compilation(artist) or ctx.disliked_track(entry)
                    or (score < 1.0 and not positive_like)):
                continue
            if not (positive_like or entry.get("catalog_id") or entry.get("recording_mbid") or
                    (s["kind"] == "finish" and radio.single_track(title, entry.get("duration")))):
                continue
            seeds.setdefault(f"discography:{key}", {**entry, "artist": artist, "title": title})
        active = {name: stored[name] for name in seeds if name in stored}
        raw_misses = cache.get("misses")
        misses = {k: v for k, v in raw_misses.items() if self._num_ok(v) and v > ctx.now} \
            if isinstance(raw_misses, dict) else {}
        source = "sc" if soundcloud_only else "yt"

        def rank(media_source):
            rows = self._rank_catalog(ctx, active, {}, misses, media_source, "discography", cautious=True,
                                      explore=expanded)
            return [c for c in rows if ctx.prefs.radio_familiar(c) or ctx.prefs.radio_feedback(c) >= 0]

        candidates = rank(source)
        want_other_artist = bool(candidates) and all(ctx.queued_artists[c["artist_key"]] for c in candidates)
        if not candidates or want_other_artist:
            attempts = 0

            def last_checked(name):
                value = active.get(name, {}).get("checked_at")
                return value if self._num_ok(value) else 0

            for name in sorted(seeds, key=last_checked):
                seed = seeds[name]
                if want_other_artist and ctx.queued_artists[radio.artist_key(seed["artist"])]:
                    continue
                pool = active.get(name, {})
                retry = pool.get("retry_at")
                if self._num_ok(retry) and retry > ctx.now:
                    continue
                until = pool.get("until")
                fresh = self._num_ok(until) and until > ctx.now
                offset = pool.get("next_offset") if fresh else 0
                artist_id = pool.get("artist_id") if fresh else None
                albums = offset is None and type(artist_id) is int and artist_id > 0
                if albums:
                    offset = pool.get("albums_offset", 0)
                if type(offset) is not int or offset < 0:
                    continue
                attempts += 1
                try:
                    tracks, artist_id, next_offset = recommendations.artist_recordings(
                        self.catalog_request, seed, artist_id=artist_id, offset=offset, albums=albums)
                except (OSError, ValueError) as e:
                    active[name] = {**pool, "retry_at": ctx.now + CATALOG_RETRY, "checked_at": ctx.now}
                    self.log("radio catalog", f"Deezer · «{seed['artist']}»: {type(e).__name__}")
                else:
                    previous = pool.get("tracks") if offset or albums else []
                    by_id = {entry["catalog_id"]: entry for entry in [*(previous or []), *tracks]}
                    active[name] = {"tracks": list(by_id.values())[-200:], "artist_id": artist_id,
                                    "next_offset": None if albums else next_offset,
                                    "until": ctx.now + (CATALOG_TTL if by_id else CATALOG_RETRY),
                                    "checked_at": ctx.now}
                    if albums:
                        active[name]["albums_offset"] = next_offset
                    self.log("radio catalog", f"Deezer · «{seed['artist']}»: {len(tracks)} записей")
                    candidates = rank(source)
                if attempts >= 2 or any(not want_other_artist or not ctx.queued_artists[c["artist_key"]]
                                        for c in candidates):
                    break
        try:
            yield from self._catalog_media(ctx, candidates, search, source, misses, unavailable,
                                           lookups=CATALOG_TRIAL_LOOKUPS, advice=advice)
            if not soundcloud_only:
                backup = rank("sc")
                backup = [c for c in backup if f"yt:{c.get('recording_mbid') or c.get('catalog_id')}" in misses]
                yield from self._catalog_media(ctx, backup, search, "sc", misses, unavailable, lookups=1)
        finally:
            if active:
                retained = {name: pool for name, pool in stored.items() if name not in active}
                retained.update(active)
                try:
                    write_json(self.f_catalog, {**cache, "pools": dict(list(retained.items())[-48:]), "misses": misses})
                except OSError:
                    pass

    def _related_candidates(self, ctx: radio.Context, search, *, soundcloud_only: bool, unavailable: dict,
                            advice=None):
        """Для открытия новых имён нужна рекомендация от двух разных подтверждённых исполнителей."""
        cache = read_json(self.f_catalog) or {}
        stored = {k: v for k, v in cache["pools"].items() if isinstance(v, dict)} \
            if isinstance(cache.get("pools"), dict) else {}
        anchors = {}
        for name, pool in stored.items():
            key = name.removeprefix("discography:")
            aid = pool.get("artist_id")
            if name != key and type(aid) is int and aid > 0 and ctx.prefs.radio_artist(key) >= 1.0:
                anchors[str(aid)] = key
        anchors = dict(sorted(anchors.items(), key=lambda pair: -ctx.prefs.radio_artist(pair[1]))[:4])
        if len(anchors) < 2:
            return
        raw = cache.get("artist_neighbors")
        neighbors = {k: raw[k] for k in anchors if isinstance(raw.get(k), dict)} if isinstance(raw, dict) else {}
        for aid in anchors:
            pool = neighbors.get(aid, {})
            until = pool.get("until")
            if self._num_ok(until) and until > ctx.now:
                continue
            try:
                names = recommendations.related_artists(self.catalog_request, int(aid))
            except (OSError, ValueError):
                neighbors[aid] = {**pool, "until": ctx.now + CATALOG_RETRY}
            else:
                neighbors[aid] = {"names": {str(i): name for i, name in names.items()}, "until": ctx.now + CATALOG_TTL}
            break
        votes = Counter()
        names = {}
        for pool in neighbors.values():
            if isinstance(pool.get("names"), dict):
                votes.update(pool["names"].keys())
                names.update(pool["names"])
        eligible = {}
        for aid, count in votes.most_common():
            name = names[aid]
            key = radio.artist_key(name)
            if (count >= 2 and str(aid).isascii() and str(aid).isdecimal() and aid not in anchors and key
                    and ctx.can_play(key) and key not in ctx.disliked_artists and not ctx.is_compilation(name)
                    and ctx.prefs.radio_artist(key) >= 0):
                eligible[f"related:{aid}"] = name
        active = {name: stored[name] for name in eligible if name in stored}
        raw_misses = cache.get("misses")
        misses = {k: v for k, v in raw_misses.items() if self._num_ok(v) and v > ctx.now} \
            if isinstance(raw_misses, dict) else {}
        source = "sc" if soundcloud_only else "yt"
        candidates = self._rank_catalog(ctx, active, {}, misses, source, "related", cautious=True)
        want_other_artist = bool(candidates) and all(ctx.queued_artists[c["artist_key"]] for c in candidates)
        if not candidates or want_other_artist:
            for pool, artist in eligible.items():
                if want_other_artist and ctx.queued_artists[radio.artist_key(artist)]:
                    continue
                cached = active.get(pool, {})
                retry = cached.get("retry_at")
                if self._num_ok(retry) and retry > ctx.now:
                    continue
                until = cached.get("until")
                fresh = self._num_ok(until) and until > ctx.now
                offset = cached.get("next_offset") if fresh else 0
                albums = fresh and offset is None
                if albums:
                    offset = cached.get("albums_offset", 0)
                if type(offset) is not int or offset < 0:
                    continue
                try:
                    tracks, _, next_offset = recommendations.artist_recordings(self.catalog_request,
                        {"artist": artist, "title": ""}, artist_id=int(pool.split(":", 1)[1]),
                        offset=offset, albums=albums)
                except (OSError, ValueError):
                    active[pool] = {**cached, "retry_at": ctx.now + CATALOG_RETRY}
                else:
                    previous = cached.get("tracks") if fresh else []
                    by_id = {entry["catalog_id"]: entry for entry in [*(previous or []), *tracks]}
                    active[pool] = {"tracks": list(by_id.values())[-200:], "until": ctx.now + CATALOG_TTL,
                                    "next_offset": None if albums else next_offset}
                    if albums:
                        active[pool]["albums_offset"] = next_offset
                    candidates = self._rank_catalog(ctx, active, {}, misses, source, "related", cautious=True)
                break
        try:
            yield from self._catalog_media(ctx, candidates, search, source, misses, unavailable,
                                           lookups=CATALOG_TRIAL_LOOKUPS, advice=advice)
        finally:
            retained = {name: pool for name, pool in stored.items() if name not in active}
            retained.update(active)
            try:
                write_json(self.f_catalog, {**cache, "pools": dict(list(retained.items())[-48:]),
                                            "artist_neighbors": neighbors, "misses": misses})
            except OSError:
                pass

    def _soundtrack_candidates(self, ctx: radio.Context, search, *, soundcloud_only: bool, unavailable: dict,
                               advice=None):
        projects, references = {}, {}
        for sig in reversed(ctx.prefs.sigs):
            key, name = sig["key"], sig["name"]
            title = clean(sig["entry"].get("title"), 200)
            if (sig["kind"] not in ("like", "finish") or ctx.prefs.radio_artist(key) < 1 or not name or not title
                    or ctx.disliked_track(sig["entry"])):
                continue
            references.setdefault(key, [])
            if len(references[key]) < 12 and title not in references[key]:
                references[key].append(title)
            if recommendations.SOUNDTRACK_SOURCE.search(title) and recommendations.title_contains(title, name):
                projects.setdefault(f"soundtrack:{key}", name)
        if not projects:
            return

        cache = read_json(self.f_catalog) or {}
        stored = cache.get("pools")
        stored = {k: v for k, v in stored.items() if isinstance(v, dict)} if isinstance(stored, dict) else {}
        pools = {key: stored[key] for key in projects if key in stored}
        anchors = {key: key.removeprefix("soundtrack:") for key in projects}
        for pool in sorted(projects, key=lambda key: -ctx.prefs.radio_artist(anchors[key])):
            until = pools.get(pool, {}).get("until")
            if self._num_ok(until) and until > ctx.now:
                continue
            try:
                tracks = recommendations.soundtrack_recordings(self.catalog_request, projects[pool],
                                                                  references[anchors[pool]])
            except (OSError, ValueError) as e:
                pools[pool] = {**pools.get(pool, {}), "until": ctx.now + CATALOG_RETRY}
                self.log("radio catalog", f"саундтрек · «{projects[pool]}»: {type(e).__name__}")
            else:
                pools[pool] = {"tracks": tracks, "until": ctx.now + (CATALOG_TTL if tracks else CATALOG_RETRY)}
                self.log("radio catalog", f"саундтрек · «{projects[pool]}»: {len(tracks)} записей")
            break

        raw_misses = cache.get("misses")
        misses = {k: v for k, v in raw_misses.items() if self._num_ok(v) and v > ctx.now} \
            if isinstance(raw_misses, dict) else {}
        source = "sc" if soundcloud_only else "yt"
        candidates = self._rank_catalog(ctx, pools, anchors, misses, source, "soundtrack", cautious=True)
        # Имя проекта в старой записи истории могло стоять вместо имени композитора.
        played = {pool: [str(e.get("title") or "") for e in ctx.history
                         if ctx.now - radio.REPEAT_SECONDS < radio._num(e.get("t")) <= ctx.now
                         and (radio.artist_key(e.get("artist")) == anchors[pool]
                              or recommendations.title_contains(str(e.get("title") or ""), name))]
                  for pool, name in projects.items()}
        fresh = [c for c in candidates if not any(recommendations.title_contains(title, c["title"])
                                                  for title in played[c["catalog_pool"]])]
        try:
            yield from self._catalog_media(ctx, fresh, search, source, misses, unavailable,
                                           lookups=CATALOG_TRIAL_LOOKUPS, advice=advice)
        finally:
            stored.update(pools)
            try:
                write_json(self.f_catalog, {**cache, "pools": dict(list(stored.items())[-48:]), "misses": misses})
            except OSError:
                pass

    def _similarity_candidates(self, ctx: radio.Context, search, provider: str, *,
                               soundcloud_only: bool, unavailable: dict, explore: bool = True, advice=None):
        """Запрашивает максимум одну понравившуюся запись у поставщика за подбор."""
        cache = read_json(self.f_catalog) or {}
        stored = {k: v for k, v in cache["pools"].items() if isinstance(v, dict)} \
            if isinstance(cache.get("pools"), dict) else {}
        known = {}
        catalog = (r for pool in stored.values() if isinstance(pool.get("tracks"), list)
                   for r in pool["tracks"] if isinstance(r, dict))
        for entry in [*ctx.history, *catalog]:
            title, artist = entry.get("title"), entry.get("artist")
            if (isinstance(title, str) and isinstance(artist, str)
                    and radio.single_track(title, entry.get("duration"))):
                key = recommendations.recording_key(artist, title)
                previous = known.get(key, {})
                known[key] = {**entry, "recording_mbid": entry.get("recording_mbid") or previous.get("recording_mbid")}
        completed = [s["entry"] for s in ctx.prefs.sigs if s["kind"] == "finish"
                     and (prefs.listened_fraction(s["entry"]) or 0) >= 0.90
                     and radio.single_track(s["entry"].get("title"), s["entry"].get("duration"))]
        used = Counter(radio.rotation_key(e["seed_artist"]) for e in [*ctx.history[-radio.WINDOW:], *ctx.queue]
                       if isinstance(e.get("seed_artist"), str))
        choices = []
        for entry in [*ctx.likes, *completed]:
            artist, title = clean(entry.get("artist"), 100), clean(entry.get("title"), 150)
            key = radio.artist_key(artist)
            score = ctx.prefs.radio_artist(key)
            if (not key or score <= 0 or ctx.is_compilation(artist) or not title or not radio.single_title(title)
                    or ctx.titles.match(title, soft=True) or ctx.disliked_track(entry)):
                continue
            track_key = recommendations.recording_key(artist, title)
            match = known.get(track_key, {})
            duration = entry.get("duration") or match.get("duration")
            if duration is not None and not radio.single_track(title, duration):
                continue
            seed = {"artist": artist, "title": title, "duration": duration,
                    "recording_mbid": entry.get("recording_mbid") or match.get("recording_mbid")}
            name = f"{provider}:{track_key[0]}"
            warm = bool(stored.get(name, {}).get("tracks"))
            priority = (ctx.vein_pressure(seed), used[radio.rotation_key(key)], not bool(duration or seed["recording_mbid"]),
                        -score, not warm, -(radio.signal_time(entry) or 0))
            choices.append((priority, name, key, seed))
        seeds, used_artists = {}, set()
        alternates = {}
        for _, name, key, seed in sorted(choices, key=lambda item: item[0]):
            artist = radio.rotation_key(key)
            if artist not in used_artists and len(seeds) < SIMILARITY_SEEDS:
                used_artists.add(artist)
                seeds[name] = (key, seed)
            elif artist in used_artists and name not in seeds:
                alternates.setdefault(artist, (name, key, seed))
        seeds.update({name: (key, seed) for name, key, seed in alternates.values()})
        pools = {name: stored[name] for name in seeds if name in stored}
        waits = cache.get("similarity_retry")
        waits = dict(waits) if isinstance(waits, dict) else {}
        until = waits.get(provider)
        if not self._num_ok(until) or until <= ctx.now:
            for name, (_, seed) in seeds.items():
                until = pools.get(name, {}).get("until")
                if self._num_ok(until) and until > ctx.now:
                    continue
                get_tracks = (recommendations.similar_recordings if provider == "labs"
                              else recommendations.soundalike_recordings)
                try:
                    tracks = get_tracks(self.catalog_request, seed)
                except (OSError, ValueError) as e:
                    self.log("radio catalog", f"{recommendations.SIMILARITY_PROVIDERS[provider]}: {type(e).__name__}")
                    pools[name] = {**pools.get(name, {}), "until": ctx.now + CATALOG_RETRY}
                    waits[provider] = ctx.now + min(90, CATALOG_RETRY)
                else:
                    pools[name] = {"tracks": tracks, "until": ctx.now + SIMILARITY_TTL}
                    waits[provider] = ctx.now + 2
                    self.log("radio catalog", f"{recommendations.SIMILARITY_PROVIDERS[provider]} · "
                                              f"«{display(seed)}»: {len(tracks)} записей")
                break
        raw_misses = cache.get("misses")
        misses = {k: v for k, v in raw_misses.items() if self._num_ok(v) and v > ctx.now} \
            if isinstance(raw_misses, dict) else {}
        source = "sc" if soundcloud_only else "yt"
        anchors = {name: value[0] for name, value in seeds.items()}
        candidates = self._rank_catalog(ctx, pools, anchors, misses, source, provider,
                                        cautious=True, explore=explore)
        try:
            yield from self._catalog_media(ctx, candidates, search, source, misses, unavailable,
                                           lookups=CATALOG_TRIAL_LOOKUPS, advice=advice)
        finally:
            try:
                retained = {name: pool for name, pool in stored.items() if name not in pools}
                retained.update(pools)
                write_json(self.f_catalog, {**cache, "pools": dict(list(retained.items())[-48:]),
                                            "misses": misses, "similarity_retry": waits})
            except OSError:
                pass

    @staticmethod
    def _rank_catalog(ctx: radio.Context, pools: dict, anchors: dict, misses: dict,
                      source: str, vein: str, *, cautious: bool = False, explore: bool = True) -> list[dict]:
        candidates = {}
        trial = vein in recommendations.SIMILARITY_PROVIDERS
        queued_seeds = Counter(e.get("catalog_pool") for e in ctx.queue + ctx.history[-6:])

        def rank(entry):
            return (ctx.vein_pressure(entry), *quality(entry))

        def quality(entry):
            if vein == "courage":
                return (ctx.last_played.get(entry["artist_key"], 0), entry["similarity_rank"])
            base = ctx.rank(entry)
            if vein in ("discography", "related", "soundtrack"):
                key = entry["artist_key"]
                return (ctx.queued_artists[key], ctx.seq[-RADIO_EXPLORE_GAP:].count(key), *base)
            if not trial:
                return base
            return (base[0] + 0.15 * entry["similarity_rank"] + 0.8 * queued_seeds[entry["catalog_pool"]], *base[1:])

        for name, group in pools.items():
            tracks = group.get("tracks")
            for index, c in enumerate(tracks if isinstance(tracks, list) else []):
                if not isinstance(c, dict):
                    continue
                mid, artist = c.get("recording_mbid"), c.get("artist")
                catalog_id = c.get("catalog_id")
                identity = mid if isinstance(mid, str) and recommendations.MBID.fullmatch(mid) else None
                if vein in ("soundalike", "discography", "related", "soundtrack") and isinstance(catalog_id, str) \
                        and recommendations.DEEZER_ID.fullmatch(catalog_id):
                    identity = catalog_id
                key = radio.artist_key(artist)
                if (not identity or f"{source}:{identity}" in misses
                        or not isinstance(artist, str) or not isinstance(c.get("title"), str)
                        or not key or not ctx.can_play(key) or ctx.is_compilation(artist)
                        or not radio.single_track(c.get("title"), c.get("duration"))
                        or ctx.recently_played(c) or ctx.disliked_track(c)
                        or ctx.titles.match(c["title"], soft=True, catalogued=True)):
                    continue
                kind = "liked" if key in ctx.liked else "explore"
                candidate = {**c, "kind": kind, "artist_key": key, "vein": vein, "similarity_rank": index,
                             "feature_tags": c.get("tags") or [], "catalog_pool": name}
                if name in anchors and key != anchors[name]:
                    candidate["seed_artist"] = anchors[name]
                if ctx.prefs and ctx.prefs.radio_avoided_genre(candidate):
                    continue
                if cautious and ctx.prefs and (ctx.prefs.radio_rejected(candidate)
                                               or not (explore or ctx.prefs.radio_familiar(candidate))):
                    continue
                if identity not in candidates or rank(candidate) < rank(candidates[identity]):
                    candidates[identity] = candidate
        return sorted(candidates.values(), key=rank)

    def _catalog_media(self, ctx, candidates, search, source: str, misses: dict, unavailable=None, *, lookups: int,
                       advice=None):
        """До загрузки принять только совпавшие по каталогу версию, исполнителя и длительность."""
        try:
            for c in candidates[:lookups]:
                q = f"{c['artist']} {c['title']}"
                if source == "sc":
                    # fetch направит конкретный трек в SoundCloud. Результат проверит _radio_verified.
                    yield {**c, "id": None, "query": q, "soundcloud_only": True}
                else:
                    try:
                        results = search(q)
                    except MusicError:
                        return
                    eligible = [r for r in results if r["id"] not in (unavailable or {})
                                and not ctx.recently_played(r) and not ctx.disliked_track(r)]
                    exact = [r for r in eligible if recommendations.media_matches(c, r)]
                    for result in exact:
                        yield {**c, "id": result["id"], "query": q}
                    if not exact and advice is not None:
                        vid = self._advise_catalog_media(ctx, c, eligible, advice)
                        if vid:
                            yield {**c, "id": vid, "query": q, "catalog_match": True}
                # Сюда доходим только если подходящего результата не приняли.
                identity = c.get("recording_mbid") or c["catalog_id"]
                misses[f"{source}:{identity}"] = ctx.now + UNAVAILABLE_TTL
        except radio.SearchInterrupted:
            return

    def _advise_catalog_media(self, ctx: radio.Context, recording: dict, results: list[dict], check) -> str | None:
        if self.catalog_advisor is None or self.mono() - self._catalog_advice_at < CATALOG_ADVICE_INTERVAL:
            return None
        if ctx.recently_played(recording) or ctx.disliked_track(recording):
            return None
        options = {}
        for result in results:
            if (radio.YT_ID_RE.fullmatch(result["id"]) and recommendations.plausible_media(recording, result)
                    and not ctx.titles.match(result["title"], catalogued=True)):
                options.setdefault(result["id"], result)
                if len(options) == 4:
                    break
        if not options or not check():
            return None
        self._catalog_advice_at = self.mono()
        payload = {"recording": {k: recording[k] for k in ("artist", "title", "duration")},
                   "options": [{k: r.get(k) for k in ("title", "duration", "artist_meta", "channel")}
                               for r in options.values()]}
        slot = self.catalog_advisor(payload)
        if type(slot) is not int or not 0 <= slot < len(options) or not check():
            return None
        vid = list(options)[slot]
        media = self._youtube_recording(vid)
        if (recommendations.verified_media_matches(recording, media)
                and not ctx.titles.match(media["found"], catalogued=True)):
            self.log("radio catalog match", f"метаданные записи {vid} подтверждены")
            return vid
        self.log("radio catalog match", f"метаданные записи {vid} не подтвердились")
        return None

    def _radio_empty_notice(self, why: str, t: float) -> bool:
        """1.8.0: событие radio_empty Хизер — радио не нашло следующую дорожку, хотя пробовало
        все доступные источники. Не чаще раза в RADIO_EMPTY_EVERY. → отправлено ли."""
        if self._prep:
            return False
        f = self.state_dir / "radio_empty.json"
        last = read_json(f) or {}
        if self._num_ok(last.get("at")) and 0 <= t - float(last["at"]) < RADIO_EMPTY_EVERY:
            return False
        vs = self.load_veins()
        kinds = Counter(v["kind"] for v in vs["veins"].values())
        closed = (f"закрыто жил {len(vs['veins'])} (пустых {kinds.get('empty', 0)}, после «не зашло» "
                  f"{kinds.get('dislike', 0)})") if vs["veins"] else "закрытых жил нет"
        text = (f"Радио не нашло следующую дорожку: {closed}; причина: {clean(why, 300)}. "
                "Подбор продолжится автоматически с соблюдением правила недели.")
        if not self.notify({"kind": "radio_empty", "text": text}):
            return False
        try:
            write_json(f, {"at": t})
        except OSError:
            pass
        self.log("radio empty", "событие Хизер отправлено")
        return True

    def _radio_verified(self, ctx: radio.Context, candidate: dict, track: dict) -> bool:
        title = track.get("found") or track.get("title")
        expected = candidate.get("artist_key") or radio.artist_key(candidate.get("artist"))
        catalogued = bool(candidate.get("recording_mbid") or candidate.get("catalog_id"))
        if candidate.get("catalog_match") is True:
            if (not catalogued or track.get("id") != candidate.get("id")
                    or not recommendations.verified_media_matches(candidate, track)):
                return False
        elif (not radio.single_track(title, track.get("duration")) or not radio.artist_matches(track, expected)
              or (catalogued and not recommendations.media_matches(candidate, track))):
            return False
        if ctx.titles.match(title, soft=ctx.soft_for({"soft": candidate.get("kind") == "liked"}, track),
                            catalogued=catalogued):
            return False
        if catalogued:
            for key in ("recording_mbid", "catalog_id"):
                if candidate.get(key):
                    track[key] = candidate[key]
        if candidate.get("fallback") and radio._track_key(title, candidate["artist"]) != \
                radio._track_key(candidate["title"], candidate["artist"]):
            return False
        self._audio_identity(track)
        return (not ctx.recently_played(track) and not ctx.disliked_track(track)
                and not ctx.recently_played(candidate) and not ctx.disliked_track(candidate))

    def _verify_queued_radio(self, entry: dict, track: dict) -> None:
        if kind := entry.get("radio"):
            titles, _ = self.title_rules()
            ctx = radio.Context({}, [], [], self.clock(), titles=titles, singles=True)
            if not self._radio_verified(ctx, {**entry, "kind": kind}, track):
                raise MusicError("скачанное аудио не совпало с записью в очереди")

    def _radio_commit(self, c: dict, track: dict, ctx: radio.Context, epoch: int, manual: bool,
                      phase: str, fb_first: bool, fails: int, t: float, *,
                      reserve: bool = False) -> tuple[bool, str] | None:
        """Скачанную кандидатку — в запас радио (те же проверки, что до 1.6.3). → итог подбора
        или None: запись не прошла проверку очереди (check_queue) и уже убрана — подбор берёт
        следующую кандидатку; строка «Жилы радио» тогда не пишется."""
        cancelled = "радио выключили, музыку остановили или сменился контекст"
        fallback = phase == "fallback"
        provider = ("Deezer" if phase == "discography" else "похожим исполнителям в Deezer" if phase == "related"
                    else recommendations.SIMILARITY_PROVIDERS.get(phase))
        if phase == "library":
            kind_ru = "из библиотеки на диске"
        elif phase == "courage":
            kind_ru = "жила смелости"
        elif phase == "artist":
            kind_ru = "от любимого исполнителя"
        elif phase == "artist_more":
            kind_ru = "по дополнительному поиску официальных записей"
        elif phase == "soundtrack":
            kind_ru = "из оригинального саундтрека"
        elif provider:
            kind_ru = f"по {provider}"
        elif phase == "catalog":
            kind_ru = "по ListenBrainz"
        elif phase == "starter":
            kind_ru = ("в любимой стороне" if c["kind"] == "liked" else "исследование") + ", готовая заранее"
        elif fallback:
            kind_ru = "запасной план: лайк хозяина"
        elif phase == "expand":
            kind_ru = ("в любимой стороне" if c["kind"] == "liked" else "исследование") + ", расширенный подбор"
        else:
            kind_ru = "в любимой стороне" if c["kind"] == "liked" else "исследование"
        features = {**track, **c}
        reason = ctx.explain(features)
        entry = {**{k: track[k] for k in ("duration", *RECORDING_FIELDS) if track.get(k)},
                 **{k: features[k] for k in RECOMMENDATION_FIELDS if features.get(k) is not None},
                 "uid": new_uid(), "title": c["title"] or track.get("title"), "query": c["query"],
                 "id": track.get("id") or c["id"], "artist": c["artist"], "artist_key": c["artist_key"],
                 "radio": c["kind"], "tags": list(c.get("tags") or [])[:5],
                 "found": track.get("found") or track.get("title"), "added": now_iso(self.clock()),
                 "vein": clean(c.get("vein"), radio.VEIN_ID_MAX) or None,
                 "why": f"радио, {kind_ru} ({clean(c['artist'], 60)})" + (f" · {reason}" if reason else "")}
        if c.get("catalog_match") is True:
            entry.update(catalog_match=True, duration=c["duration"])
        with self._lock(timeout=10.0):
            if self._prep:
                if self.alive():
                    return False, "музыка уже запущена"
                if any((x.get("artist_key") or radio.artist_key(x.get("artist"))) == entry["artist_key"]
                       for x in self.load_starters()):
                    return None
                if self._starters_add([entry]):
                    self.log("starters", f"приготовила: {display(entry)} [{entry['id']}]")
                    return True, ""
                return None
            st = self.load()
            if not (st["radio"] and (manual or st["autoplay"]) and st["radio_epoch"] == epoch):
                self.log("radio cancelled", display(entry))
                self._forget_files(st, [entry])
                return False, cancelled
            if phase == "courage" and self._radio_ready(st) < RADIO_COURAGE_READY:
                return None
            if reserve:
                taste, history = self.load_taste(), self.load_history()
                now = self.clock()
                check = radio.Context(taste, history, [], now, current=st["now"], singles=True,
                                      compilation_keys=self.compilation_keys(), avoid_artist_cycles=True)
                ready = self.load_starters()
                order = [*st["queue"], entry]
                pf = self._radio_preferences(taste, history, now, None)
                if (str(entry["uid"]) in radio.check_queue(check, order)
                        or any(same_track(e, entry) for e in ready)
                        or pf.radio_avoided_genre(entry)
                        or (entry.get("vein") != "courage" and pf.radio_rejected(entry))):
                    return None
                if not self._starters_add([entry]):
                    return None
                self._radio_filled(st)
                self.save(st)
                self._publish_locked(st)
                self.log("radio ready", f"подготовила: {display(entry)}")
                return True, ""
            if len(st["queue"]) >= QUEUE_MAX:
                self._forget_files(st, [entry])
                return True, ""
            # третью держим, если она уже скачана (пока качали, очередь могли пополнить)
            entry["radio_slot"] = [st["radio_n"], list(st["radio_triple"])]
            st["queue"].append(entry)
            st["radio_n"], st["radio_triple"] = radio.advance_counters(st["radio_n"], st["radio_triple"], c)
            # пока качали, последовательность могла измениться (ручная запись, «не зашло»)
            kept = not any(d is entry for d in self._radio_tidy(st))
            if kept:
                if phase == "starter":
                    self._starters_remove(entry["id"])
                self._radio_filled(st)
            self.save(st)
            self._publish_locked(st)           # radio_buffer и queue_length в now.json
        if not kept:
            self.log("radio", f"не прошла проверку очереди, беру следующую: {display(entry)} [{entry['id']}]")
            return None
        title = clean(entry["title"], 60)
        if phase == "library":
            head = f"Жилы радио {hhmm(t)}: из библиотеки на диске — «{title}»"
        elif provider:
            head = f"Радио {hhmm(t)}: {provider} — «{title}»"
        elif phase == "catalog":
            head = f"Радио {hhmm(t)}: ListenBrainz — «{title}»"
        elif phase == "starter":
            head = f"Жилы радио {hhmm(t)}: готовая заранее — «{title}»"
        elif not fallback:
            rec = next((r for r in ctx.vein_report if r["vein"] == c.get("vein")), None)
            label = radio.vein_label(rec) if rec else f"«{clean(c['artist'], 40)}»"
            head = f"Жилы радио {hhmm(t)}: взяла по жиле {label}: «{title}»"
            if phase == "expand":
                head = (f"Жилы радио {hhmm(t)}: основные жилы не дали — расширила, взяла по жиле "
                        f"{label}: «{title}»")
        elif fb_first:
            head = f"Жилы радио {hhmm(t)}: {fails} неудачных подбора подряд — запасной план «{title}» (лайк хозяина)"
        else:
            head = f"Жилы радио {hhmm(t)}: жилы не дали — запасной план «{title}» (лайк хозяина)"
        self._veins_after_pick(ctx, head, t)
        mark = {"fallback": " (запасной план)", "expand": " (расширение)", "library": " (библиотека)",
                "courage": " (жила смелости)",
                "artist": " (любимый исполнитель)", "artist_more": " (расширенный поиск записей)",
                "starter": " (готовая заранее)", "catalog": " (ListenBrainz)", "soundtrack": " (саундтрек)"}
        origin = f" ({provider})" if provider else mark.get(phase, "")
        self.log("radio", f"{c['kind']}{origin}: {display(entry)} [{entry['id']}]")
        return True, ""

    def autoplay(self, on) -> tuple[bool, str]:
        if isinstance(on, str):
            v = on.strip().lower()
            on = True if v in ("on", "true", "1", "вкл", "да") else False if v in ("off", "false", "0", "выкл", "нет") else None
        if not isinstance(on, bool):
            return False, "on — true (включить радио) или false (выключить)."
        if on:
            self.ensure_radio_defaults()
        ctx = radio.Context(self.load_taste(), self.load_history(), [], self.clock(),
                            compilation_keys=self.compilation_keys(), singles=True)
        if on and not ctx.liked:
            return False, ("Радио подбирает по лайкам, а в taste.json нет ни одного понравившегося "
                           "исполнителя без «не зашло». Сначала music_like по его реакции.")
        try:
            with self._lock():
                st = self.load()
                if not on:
                    was = st["radio"]
                    n = sum(1 for e in st["queue"] if e.get("radio"))
                    self._radio_off(st)
                    self.save(st)
                    self._publish_locked(st)
                    if was:
                        self.log("radio", "выключено")
                    return True, (("Радио выключено." + (f" Его дорожек убрала из очереди: {n}." if n else ""))
                                  if was else "Радио и так выключено.")
                if not st["radio"]:
                    st.update(radio=True, radio_epoch=st["radio_epoch"] + 1, radio_n=0, radio_triple=[],
                              radio_fails=0, radio_retry_at=None, radio_wait=None)
                playing = bool(st["now"]) and self.alive()
                unloop = None
                if playing and st["now"].get("loop"):
                    try:
                        self.ipc("set_property", "loop-file", "no")
                        st["now"]["loop"] = False
                        unloop = True
                    except IpcError:
                        unloop = False
                self.save(st)
                self._publish_locked(st)
        except Busy as e:
            return False, str(e)
        self.log("radio", "включено")
        names = ", ".join(a["name"] for a in ctx.liked_order()[:6])
        parts = [f"Радио включено. Ориентиры вкуса: {names}. "
                 "Подбираю отдельные треки, чередую исполнителей и соблюдаю семь суток без повторов."]
        if playing:
            if unloop:
                parts.append(f"Текущую сняла с повтора. Запас на {RADIO_BUFFER_SECONDS // 60} минут "
                             f"начинаю подбирать сразу, по одной.")
            elif unloop is False:
                parts.append("Текущая на повторе, и снять повтор не вышло (mpv не ответил) — радио "
                             "начнётся после music_next.")
            else:
                parts.append(f"Запас на {RADIO_BUFFER_SECONDS // 60} минут начинаю подбирать сразу, по одной "
                             f"(скачиваю заранее, чтобы ⏭ срабатывал без ожидания).")
            self.ensure_watcher()
        else:
            parts.append("Сейчас ничего не играет; из тишины радио само не включается — начнётся после "
                         "следующего music_play (или music_next), и тогда дорожки пойдут одна за другой.")
        return True, " ".join(parts)

    @staticmethod
    def _flock_for(fd: int, seconds: float) -> bool:
        """Взять замок, подождав немного: watcher_running() держит его лишь мгновение,
        а настоящий сторож — всё время."""
        deadline = time.monotonic() + seconds
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return True
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    return False
                time.sleep(0.05)

    def watch(self, tick: float = WATCH_TICK) -> None:
        """Цикл сторожа. Один на папку состояния (замок watch.lock); выходит, когда музыки нет."""
        self._dirs()
        fd = os.open(self.f_watch, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
        if not self._flock_for(fd, 2.0):
            os.close(fd)
            return
        try:
            self.reconcile()                    # 1.5.1: сирота от прежнего сбоя — подхватить
        except Exception as e:  # noqa: BLE001 — сторож должен запуститься в любом случае
            self.log("watcher error", f"сироты: {type(e).__name__}: {e}")
        try:
            self.radio_title_purge()            # 1.6.1: старые «миксы» из запаса — долой
        except Exception as e:  # noqa: BLE001
            self.log("watcher error", f"запас радио: {type(e).__name__}: {e}")
        self.ensure_voice_defaults()
        try:
            self.migrate_state()                # 1.6.4: «forever» и разделение «M D», один раз
        except Exception as e:  # noqa: BLE001 — сторож должен запуститься в любом случае
            self.log("watcher error", f"миграция: {type(e).__name__}: {e}")
        worker: threading.Thread | None = None
        idle = None
        if self.desk_watch:                     # простой ввода — пока играет музыка
            idle = desk.IdleWatch(self.f_desk)
            idle.start()
        next_tick = next_pub = next_sound = 0.0
        next_clean = time.monotonic() + 60       # 1.8.0: чистка tmp/music — через минуту, потом раз в час
        keep = True
        duck_err = None
        try:
            while True:
                # звук (разговор, голос, чужой звук) — раз в duck_poll_s, now.json — раз в секунду,
                # шаг — раз в tick; пока идёт плавное приглушение — шаг громкости раз в FADE_STEP
                poll = self.config()["duck_poll_s"]
                step = min(poll, PUBLISH_EVERY, tick)
                if time.monotonic() >= next_tick:
                    next_tick = time.monotonic() + tick
                    try:
                        keep, entry = self.tick()
                    except Exception as e:  # noqa: BLE001 — сторож не должен падать молча посреди музыки
                        self.log("watcher error", f"{type(e).__name__}: {e}")
                        keep, entry = self.alive(), None     # музыки нет — не крутимся вхолостую
                    if entry and (worker is None or not worker.is_alive()):
                        # один фоновый поток на всё: загрузка заранее или подбор для «радио»
                        job = (self._refill_radio, ()) if entry.get("radio_job") else (self.prefetch, (entry,))
                        worker = threading.Thread(target=job[0], args=job[1], daemon=True)
                        worker.start()
                    if not keep and (worker is None or not worker.is_alive()):
                        self.publish(timeout=1.0)    # «ничего не играет» (если ещё не записано)
                        # Отпускаем замок и смотрим ещё раз: вдруг музыку включили, пока мы решали выйти
                        fcntl.flock(fd, fcntl.LOCK_UN)
                        if not self.alive():
                            return
                        if not self._flock_for(fd, 2.0):
                            return                   # уже работает новый сторож
                        keep = True
                if keep:
                    try:
                        if time.monotonic() >= next_sound:
                            next_sound = time.monotonic() + poll
                            self.sound_step()
                        self.ramp_step()
                        duck_err = None
                    except Exception as e:  # noqa: BLE001 — сбой детектора не должен ронять сторожа
                        msg = f"{type(e).__name__}: {e}"
                        if msg != duck_err:          # одна и та же ошибка — в журнал один раз
                            self.log("duck error", msg)
                            duck_err = msg
                    if time.monotonic() >= next_pub:
                        next_pub = time.monotonic() + PUBLISH_EVERY
                        self.publish(timeout=0.5)    # позиция для панели; занято — через секунду
                    if time.monotonic() >= next_clean:
                        next_clean = time.monotonic() + CLEANUP_EVERY
                        try:
                            self.cleanup()           # 1.8.0: радио идёт сутками — чистим на ходу
                        except Exception as e:  # noqa: BLE001 — чистка не роняет сторожа
                            self.log("watcher error", f"чистка: {type(e).__name__}: {e}")
                # решаем после шага: приглушение, начатое на этом шаге, идёт ровно, шагами по 0,1 с
                time.sleep(min(step, FADE_STEP) if self._vramp is not None else step)
        finally:
            if idle is not None:
                idle.stop.set()
            os.close(fd)

    # ============================================================ инструменты
    def _entry(self, query, video_id, title=None) -> dict:
        vid = None
        q = None
        if video_id is not None and str(video_id).strip():
            vid = str(video_id).strip()
            m = YT_URL_RE.match(vid)
            if m:
                vid = m.group(1)
            if not ID_RE.match(vid):
                raise MusicError("video_id — 11 символов из букв, цифр, «-» и «_» (id ролика YouTube)")
        if query is not None and str(query).strip():
            raw = CTRL_RE.sub(" ", str(query)).strip()
            m = YT_URL_RE.match(raw)
            if m and not vid:
                vid = m.group(1)
            elif URL_RE.search(raw):
                raise MusicError("ссылки принимаю только на YouTube; иначе напиши словами, что искать")
            else:
                q = re.sub(r"\s+", " ", raw)[:200]
        if not q and not vid:
            raise MusicError("нужно query (что искать) или video_id")
        return {"uid": new_uid(), "title": clean(title, 200) or q or vid, "query": q, "id": vid,
                "added": now_iso(self.clock())}

    def recently_played(self, track: dict, seconds: float = MANUAL_REPEAT_SECONDS) -> float | None:
        """Когда эта дорожка звучала последний раз, если это было за последние seconds (по номеру
        и по нормализованному названию, как у радио); иначе None."""
        t = self.clock()
        vid = str(track.get("id") or "")
        # сверяем название заказа и с «названием», и с «исполнитель + название» из истории
        keys = {radio._track_key(track.get(f), a) for f in ("title", "found", "query")
                if track.get(f) for a in (None, track.get("artist"))} - {""}
        last = None
        for h in self.load_history():
            ht = float(h.get("t") or 0)
            if t - ht >= seconds or ht > t:
                continue
            hkeys = {radio._track_key(h.get("title"), None),
                     radio._track_key(h.get("title"), h.get("artist"))}
            if (vid and str(h.get("id") or "") == vid) or hkeys & keys:
                last = max(last or 0.0, ht)
        return last

    def _repeat_refusal(self, track: dict, repeat) -> str | None:
        """1.10.0: правило хозяина — одна и та же дорожка не чаще раза в 72 часа."""
        if repeat:
            return None
        last = self.recently_played(track)
        if last is None:
            return None
        return (f"«{clean(track.get('title') or track.get('query'), 80)}» уже звучала "
                f"{fmt_ago(self.clock() - last)} назад, а правило хозяина — одна и та же не чаще "
                f"раза в {int(MANUAL_REPEAT_SECONDS // 3600)} ч. Поставь другую. Если он сам "
                f"попросил именно её — повтори вызов с repeat=true.")

    def play(self, query=None, video_id=None, why=None, loop=None, force=False,
             repeat=False) -> tuple[bool, str]:
        """loop=None — по умолчанию: по кругу, а при включённом радио — один раз (иначе радио
        никогда не дойдёт до следующей). repeat — можно дорожку, звучавшую за последние 72 ч.
        1.10.0: без query и video_id — «включи музыку»: радио и сразу дорожка из готовых."""
        if not (query and str(query).strip()) and not (video_id and str(video_id).strip()):
            if self.alive():
                return False, "Музыка уже играет. Другую дорожку — music_next, конкретную — query."
            ok, text = self.autoplay(True)
            if not ok:
                return False, text
            epoch = self.load()["radio_epoch"]
            ok, text = self.next(force=bool(force))
            if not ok:
                with self._lock():
                    st = self.load()
                    if st["radio"] and st["radio_epoch"] == epoch and st["radio_fails"] and not self.alive():
                        st["autoplay"] = True
                        self.save(st)
                        self._publish_locked(st)
                        self.ensure_watcher()
            return ok, (text + " Радио включено: дальше подбираю сама." if ok else text)
        try:
            entry = self._entry(query, video_id)
        except MusicError as e:
            return False, str(e)
        refusal = self._repeat_refusal(entry, repeat)       # до загрузки: по номеру и запросу
        if refusal:
            self.log("play refused", refusal)
            return False, refusal
        radio_on = self.load()["radio"]
        if loop is None:
            loop = not radio_on
        why = clean(why, 200) or None
        self.ensure_voice_defaults()             # 1.6.0: настройки голоса в config.json — при первом запуске
        refusal = self.preflight(bool(force))
        if refusal:
            self.log("play refused", refusal)
            return False, refusal
        self.cleanup()
        try:
            track = self.fetch(entry)
        except MusicError as e:
            self.log("download failed", f"{entry['title']}: {e}")
            return False, f"Не скачалось: {e}. Музыка не играет."
        refusal = self._repeat_refusal(track, repeat)       # после: по тому, что нашлось
        if refusal:
            self.log("play refused", refusal)
            return False, refusal + " Музыка не переключилась."
        try:
            ok, text = self._start(track, loop=bool(loop), why=why, source="play", force=bool(force),
                                   how="play")
        except Busy as e:
            return False, str(e)
        if ok and radio_on:
            text += (" Радио включено, но эта на повторе — оно ждёт music_next." if loop else
                     " Радио включено: после неё подберу следующую сама.")
        return ok, text

    def pause(self) -> tuple[bool, str]:
        if not self.alive():
            return False, "Ничего не играет."
        try:
            self.ipc("set_property", "pause", True)
            with self._lock():
                st = self.load()
                # ручная пауза (в том числе поверх автопаузы и паузы на разговор): сама она
                # никогда не снимается
                st.update(paused_by="heather", auto_paused=None, voice_paused=False, voice_pause=None)
                self.save(st)
                self._publish_locked(st)
        except (IpcError, Busy) as e:
            return False, f"Не получилось поставить на паузу: {clean(e, 120)}"
        self.log("pause", "по просьбе")
        return True, f"Пауза: «{display(self.load()['now'])}». Продолжить — music_resume."

    def resume(self, force=False) -> tuple[bool, str]:
        if not self.alive():
            return False, "Ничего не играет — продолжать нечего. Включить заново — music_play."
        if self.recording():
            return False, "Идёт запись экрана — не продолжаю."
        try:
            if not self.ipc("get_property", "pause"):
                return True, "И так играет."
        except IpcError as e:
            return False, f"mpv не ответил: {clean(e, 120)}"
        talk = self.talk_active()
        if talk and not force:
            mi = self.voice_mode()
            return False, (f"Идёт голосовой разговор ({self._mode_words(mi)}) — не продолжаю: музыка "
                           f"ждёт его конца" + (" и продолжит сама." if self.load()["paused_by"] == "voice"
                                                 else ".") + " Если хозяин прямо просит — force=true.")
        if not force:
            inputs = self.sink_inputs()
            if inputs is None:
                return False, "Не смогла проверить звук: pactl не ответил."
            busy = self.foreign_audio(inputs)
            if busy:
                auto = self.load()["paused_by"] == "auto"
                return False, ("Хозяин сейчас слушает своё: " + "; ".join(busy[:4]) +
                               ". Не продолжаю поверх; если он просит — force=true." +
                               (" Музыка на автопаузе: продолжу сама, когда его звук стихнет." if auto else ""))
        try:
            with self._lock():
                st = self.load()
                # громкость могла остаться на нуле, если затухание оборвалось, или посередине
                # плавного приглушения на её голос (1.6.0) — выставить выбранную × приглушение
                try:
                    self.ipc("set_property", "volume", self._eff_volume(st))
                except IpcError:
                    pass
                self.ipc("set_property", "pause", False)
                # ручное продолжение снимает автопаузу и паузу на разговор; с force — поверх его
                # звука (и разговора), тогда этих пауз не будет, пока звук не стихнет (разговор
                # не кончится)
                st.update(paused_by=None, note=None, auto_paused=None, duck_hold=bool(force),
                          voice_paused=False, voice_pause=None, voice_hold=bool(force and talk))
                self.save(st)
                self._publish_locked(st)
        except (IpcError, Busy) as e:
            return False, f"Не получилось продолжить: {clean(e, 120)}"
        self.log("resume", "по просьбе")
        return True, f"Продолжаю «{display(self.load()['now'])}»."

    def stop(self) -> tuple[bool, str]:
        try:
            with self._lock():
                st = self.load()
                was = self.alive()
                ev = None
                if was:
                    ev = self._track_event(st["now"], "stop", self.clock(), self._ipc_pos())
                    self.kill(fade=self.fade_seconds)
                cur = st["now"]
                if cur:
                    st["last"] = cur
                radio_was = st["radio"]
                st.update(now=None, autoplay=False, sleep_at=None, session_at=None,
                          paused_by=None, note=None, wait_since=None, ui_error=None,
                          auto_paused=None, duck_hold=False, voice_paused=False, voice_pause=None,
                          voice_hold=False, voice_ducked=False)
                self._radio_off(st)              # и автоподбор, и его дорожки в очереди
                self.save(st)
                self._publish_locked(st)         # «ничего не играет» — один раз
        except Busy as e:
            return False, str(e)
        self._commit_events([ev])
        removed = self.cleanup()
        self.log("stop", display(cur) if cur else "ничего не играло")
        self.spawn_prepare()                 # 1.10.0: чтобы следующий старт был мгновенным
        text = f"Остановила «{display(cur)}»." if was and cur else (
            "Остановила музыку." if was else "И так ничего не играло.")
        if radio_was:
            # 1.7.0: Хизер забывала включить радио обратно — и ⏭ оставалась без запаса
            text += " Радио выключено: при следующем запуске включи music_autoplay."
        if removed:
            text += f" Убрала старых файлов: {removed}."
        if st["queue"]:
            text += f" Очередь ({len(st['queue'])}) сохранена — music_next продолжит."
        return True, text

    def volume(self, level) -> tuple[bool, str]:
        try:
            v = int(round(float(level)))
        except (TypeError, ValueError, OverflowError):
            return False, "Громкость — число от 0 до 100."
        if not 0 <= v <= 100:
            return False, "Громкость — число от 0 до 100."
        capped = v > MAX_VOLUME
        v = min(v, MAX_VOLUME)
        try:
            with self._lock():
                st = self.load()
                st["volume"] = v
                self.save(st)
                eff = self._eff_volume(st)       # 1.6.0: с приглушением на её голос, если оно есть
        except Busy as e:
            return False, str(e)
        live = ""
        if self.alive():
            try:
                self.ipc("set_property", "volume", eff)
                live = " Сразу применила к тому, что играет."
                if st["voice_ducked"]:
                    live += (f" Сейчас музыка приглушена на мой голос ({self._num(eff)}); когда замолчу, "
                             f"станет {v}.")
            except IpcError:
                live = " К текущей дорожке применить не вышло (mpv не ответил), будет со следующей."
        self.log("volume", str(v))
        self.publish()
        return True, (f"Громкость {v}." + (f" Выше {MAX_VOLUME} не ставлю — это предел." if capped else "") + live)

    def next(self, force=False, auto=False, how: str = "next") -> tuple[bool, str]:
        """Первая из очереди, один проход. Нескачиваемые убираются из очереди (до трёх подряд).
        auto=True — автопереход сторожа: отменяется, если тем временем вызвали music_stop или
        убрали запись из очереди.
        В пробном радио переключение использует готовые файлы, а запас пополняет сторож."""
        try:
            with self._lock():
                st0 = self.load()
                if self._radio_tidy(st0):
                    self.save(st0)
        except Busy as e:
            return False, str(e)
        ready_only = st0["radio"] and self._similarity_trial()
        radio_pick = not st0["queue"] and st0["radio"] and not auto and not ready_only
        if not st0["queue"] and not (radio_pick or ready_only):
            if auto and st0["radio"]:
                return False, AUTO_CANCELLED
            return False, "Очередь пуста. Добавить — music_queue(action=add, query=…)."
        refusal = self.preflight(bool(force))
        if refusal:
            self.log("next refused", refusal)
            return False, refusal
        if radio_pick and not self.load()["queue"]:
            self.log("next", "запас радио пуст — подбираю сейчас")
            ok, why = self._radio_pick_safe(manual=True, force=bool(force))
            if not ok:
                if why == "подбор уже идёт":
                    return False, "Радио уже подбирает следующую дорожку. Запас пока пуст."
                return False, f"Очередь пуста, а радио не нашло следующую: {clean(why, 240)}. Музыка не переключилась."
        failed = []
        while len(failed) < (QUEUE_MAX if ready_only else 3):
            st = self.load()
            if st["radio"] and len(st["queue"]) > 1 and all(e.get("radio") for e in st["queue"][:2]):
                try:
                    with self._lock():
                        st = self.load()
                        if auto and not st["autoplay"]:
                            return False, AUTO_CANCELLED
                        when = self.clock()
                        context = self.context_now(when, st)
                        event = None
                        if not auto and st["now"] and self.alive():
                            event = self._track_event(st["now"], how, when, self._ipc_pos())
                        if self._radio_reorder(st, self.load_taste(), when, context, event):
                            self.save(st)
                except Busy as b:
                    return False, str(b)
            if auto and not st["autoplay"]:
                return False, AUTO_CANCELLED
            q = st["queue"]
            if not q and ready_only and st["radio"]:
                try:
                    with self._lock():
                        st = self.load()
                        if auto and not st["autoplay"]:
                            return False, AUTO_CANCELLED
                        if st["radio"] and not st["queue"] and not self._take_ready_radio(st) and not auto:
                            self.log("radio ready", "нет готовой записи для переключения")
                            st["autoplay"] = True
                            self._request_radio_refill(st)
                            self.save(st)
                        q = st["queue"]
                except Busy as b:
                    return False, str(b)
                if not q and not auto:
                    self.ensure_watcher()
                    return False, RADIO_EMPTY_RESERVE
            if not q:
                if auto and st["radio"] and not failed:
                    return False, AUTO_CANCELLED     # запас убрали, пока шли проверки: сторож подождёт подбор
                break
            entry = q[0]
            try:
                if ready_only and entry.get("radio"):
                    path = self._cached(entry.get("id"))
                    if path is None:
                        raise MusicError("готовый аудиофайл пропал")
                    track = self._from_cache(entry, entry["id"], path)
                else:
                    track = self.fetch(entry)
                self._verify_queued_radio(entry, track)
            except MusicError as e:
                failed.append(f"«{clean(entry.get('title'), 80)}» ({clean(e, 120)})")
                self.log("download failed", f"{clean(entry.get('title'), 80)}: {e}")
                try:
                    with self._lock():
                        st = self.load()
                        if entry.get("radio"):
                            self._radio_drop(st, lambda e: e.get("uid") == entry.get("uid"))
                        else:
                            st["queue"] = [x for x in st["queue"] if x.get("uid") != entry.get("uid")]
                        self.save(st)
                except Busy as b:
                    return False, str(b)
                continue
            kind = entry.get("radio") if entry.get("radio") in ("liked", "explore") else None
            if kind and entry.get("artist"):
                track["artist"] = clean(entry["artist"], 100)   # как считал подбор (для разнообразия)
            if isinstance(entry.get("tags"), list) and entry["tags"]:
                track["tags"] = [clean(x, 30) for x in entry["tags"]][:5]   # метки подбора — для весов
            if kind and isinstance(entry.get("vein"), str) and entry["vein"]:
                track["vein"] = clean(entry["vein"], radio.VEIN_ID_MAX)   # 1.6.3: «не зашло» закроет жилу
            if kind:
                track.update({k: entry[k] for k in RECOMMENDATION_FIELDS if entry.get(k) is not None})
            try:
                ok, text = self._start(track, loop=False, why=entry.get("why"), source="queue",
                                       pop_uid=entry.get("uid"), force=bool(force), auto=auto,
                                       radio_kind=kind, how=None if auto else how)
            except Busy as b:
                return False, str(b)
            if failed:
                text += " Не скачались и убраны из очереди: " + "; ".join(failed) + "."
            return ok, text
        if auto and self.load()["radio"]:
            return False, AUTO_CANCELLED
        return False, ("Не скачались и убраны из очереди: " + "; ".join(failed) +
                       ". Музыка не переключилась." if failed else "Очередь пуста.")

    # ------------------------------------------------------------ назад
    def _requeue_entry(self, t: dict) -> dict:
        """Запись очереди из дорожки, которая играла, когда нажали «назад»: она пойдёт следующей.
        Не помечается как радио: радио её не уберёт из очереди и не будет считать своей."""
        e = self._back_entry(t)
        return {"uid": new_uid(), "title": e["title"] or e["query"] or e["id"] or "без названия",
                "query": e["query"], "id": e["id"], "artist": e["artist"] or None, "tags": e["tags"],
                "added": now_iso(self.clock()), "why": "вернулась в очередь после «назад»"}

    def _prev_target(self, st: dict | None = None) -> tuple[dict | None, bool]:
        """Куда ведёт «назад». Что-то играет — к дорожке перед ней (вершина стека). Ничего не
        играет — к последней игравшей (st.now/st.last), а если её нет — к вершине стека.
        → (запись как в стеке, взята ли из стека)."""
        st = self.load() if st is None else st
        playing = bool(st["now"]) and self.alive()
        if not playing:
            t = st["now"] or st["last"]
            if t and (t.get("id") or t.get("query")):
                return self._back_entry(t), False
        back = self.load_back()
        for e in reversed(back):
            if playing and same_track(e, st["now"]):
                continue                    # та же, что играет, — «назад» к ней бессмысленно
            return e, True
        return None, False

    def prev(self, force=False) -> tuple[bool, str]:
        """music_prev: вернуться к предыдущей дорожке. Текущая встаёт первой в очередь. Это не
        пропуск: сигнала «пропустил» для весов вкуса нет."""
        target, from_back = self._prev_target()
        if not target:
            return False, ("Возвращаться некуда: истории ещё нет (стек «назад» пуст — сюда попадают "
                           "дорожки, после которых включилась другая).")
        refusal = self.preflight(bool(force))
        if refusal:
            self.log("prev refused", refusal)
            return False, refusal
        self.cleanup()
        try:
            track = self.fetch({"id": target.get("id"), "query": target.get("query"),
                                "title": target.get("title")})
        except MusicError as e:
            self.log("download failed", f"назад: {clean(target.get('title'), 80)}: {e}")
            return False, f"Предыдущая «{display(target)}» не скачалась: {e}. Музыка не переключилась."
        if target.get("artist"):
            track["artist"] = clean(target["artist"], 100)
        if target.get("tags"):
            track["tags"] = list(target["tags"])[:5]
        # повтор — как было у прежнего запуска, иначе один раз (чтобы потом пошла очередь)
        loop = bool(target.get("loop")) and not from_back and not self.load()["radio"]
        try:
            ok, text = self._start(track, loop=loop, why="назад к предыдущей", source="prev",
                                   force=bool(force), how=None, back=True,
                                   back_t=target.get("t") if from_back else None)
        except Busy as b:
            return False, str(b)
        if ok:
            text = "Вернулась назад. " + text
        return ok, text

    # ------------------------------------------------------------ now.json для панели
    def _json_cached(self, path: Path) -> dict | None:
        """read_json с памятью по mtime и размеру: now.json пишется раз в секунду, а taste и
        history меняются редко."""
        try:
            s = os.stat(path)
            key = (s.st_mtime_ns, s.st_size, s.st_ino)
        except OSError:
            self._jcache.pop(str(path), None)
            return None
        hit = self._jcache.get(str(path))
        if hit and hit[0] == key:
            return hit[1]
        d = read_json(path)
        self._jcache[str(path)] = (key, d)
        return d

    def job_running(self) -> bool:
        """Идёт ли фоновая смена дорожки из панели (ui.py держит замок ui-job.lock)."""
        try:
            fd = os.open(self.f_ui_job, os.O_RDONLY | os.O_CLOEXEC)
        except OSError:
            return False
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
            return False
        except BlockingIOError:
            return True
        finally:
            os.close(fd)

    def snapshot(self, st: dict | None = None) -> dict:
        """Состояние для панели — то, что пишется в now.json. Ничего не меняет.
        playing — mpv жив (в том числе на паузе); когда ничего не играет, title/artist/duration
        и my_signal — о последней игравшей (её отметит like и включит prev)."""
        st = self.load() if st is None else st
        t = self.clock()
        now = st["now"]
        playing = bool(now) and self.alive()
        waiting = not playing and st["radio"] and st["autoplay"]
        track = now or st["last"] or {}
        paused, pos, dur = False, 0.0, track.get("duration")
        if playing:
            try:
                paused = bool(self.ipc("get_property", "pause", timeout=0.5))
            except IpcError:
                pass
            for prop in ("time-pos", "duration"):
                try:
                    v = float(self.ipc("get_property", prop, timeout=0.5))
                except (IpcError, TypeError, ValueError):
                    continue
                if prop == "time-pos":
                    pos = v
                else:
                    dur = v
        try:
            dur = round(float(dur), 1) if dur is not None else None
        except (TypeError, ValueError):
            dur = None
        sleep_left = None
        if (playing or waiting) and st["sleep_at"]:
            sleep_left = max(0, int((float(st["sleep_at"]) - t + 59) // 60))
        signal_ = None
        if track:
            taste = self._json_cached(self.f_taste) or {}
            for kind, word in (("likes", "like"), ("dislikes", "dislike")):
                items = taste.get(kind) if isinstance(taste.get(kind), list) else []
                if any(isinstance(x, dict) and same_track(x, track) for x in items):
                    signal_ = word
        hist = self._json_cached(self.f_history) or {}
        has_prev = bool(not playing and track and (track.get("id") or track.get("query"))) or \
            any(isinstance(x, dict) and (x.get("id") or x.get("query")) and not (playing and same_track(x, now))
                for x in (hist.get("back") if isinstance(hist.get("back"), list) else []))
        return {"playing": playing, "paused": paused and playing, "radio_waiting": waiting,
                "radio_retry_seconds": (max(0, math.ceil((st["radio_retry_at"] or t) - t)) if waiting else 0),
                "why": clean(track.get("why"), 250),
                "radio_note": (clean(st["note"], 300) or None) if waiting else None,
                "title": clean(track.get("title") or track.get("query"), 200),
                "artist": clean(track.get("artist"), 100),
                "position": round(max(0.0, pos), 1), "duration": dur,
                "volume": st["volume"], "radio": st["radio"], "sleep_minutes_left": sleep_left,
                "my_signal": signal_, "queue_length": len(st["queue"]), "has_prev": has_prev,
                "loading": self.job_running(), "load_error": st["ui_error"],
                "radio_buffer": self._radio_ready(st),          # 1.4.0: готовые дорожки запаса
                "radio_ready_seconds": round(self._ready_seconds(st["queue"])) if st["radio"] else 0,
                # 1.5.0: включена ли автопауза на чужой звук и стоит ли она сейчас
                "duck": self.config()["duck"],
                "auto_paused": bool(playing and paused and st["paused_by"] == "auto"),
                # 1.6.0: пауза на голосовой разговор и приглушение на её голос
                "voice_paused": bool(playing and paused and st["paused_by"] == "voice"),
                "voice_ducked": bool(playing and not paused and st["voice_ducked"]),
                # 1.8.0: ползунок «музыка на фоне голоса» (voice_duck_level, %)
                "duck_level": int(round(self.voice_config()["voice_duck_level"] * 100)),
                "updated_at": round(time.time(), 3)}

    def _publish_locked(self, st: dict) -> dict | None:
        """Под замком состояния: записать now.json атомарно (временный файл и rename). Когда
        ничего не играет, тот же снимок второй раз не пишется («остановка» — один раз).
        Сбой здесь музыку не трогает."""
        try:
            snap = self.snapshot(st)
            if not (snap["playing"] or snap["radio_waiting"] or snap["loading"]):
                old = read_json(self.f_now)
                if old and {k: v for k, v in old.items() if k != "updated_at"} == \
                        {k: v for k, v in snap.items() if k != "updated_at"}:
                    return snap
            write_json(self.f_now, snap)
            return snap
        except Exception as e:  # noqa: BLE001 — панель подождёт, музыка важнее
            self.log("now.json", f"не записан: {type(e).__name__}: {e}")
            return None

    def publish(self, timeout: float = 2.0) -> dict | None:
        """now.json вне замка: взять замок (недолго), записать. Занято — пропустить: сторож
        перепишет через секунду."""
        try:
            with self._lock(timeout=timeout):
                return self._publish_locked(self.load())
        except (Busy, OSError):
            return None

    def set_ui_error(self, text: str | None) -> None:
        """Фоновая смена дорожки из панели не удалась (или ошибка снята) — видно в now.json."""
        try:
            with self._lock(timeout=5.0):
                st = self.load()
                if text == RADIO_RESERVE_ERROR and self._radio_ready(st):
                    return
                st["ui_error"] = clean(text, 300) if text else None
                self.save(st)
                self._publish_locked(st)
        except (Busy, OSError):
            pass

    def paused(self) -> bool | None:
        """На паузе ли mpv: True/False, None — ничего не играет или mpv не ответил."""
        if not self.alive():
            return None
        try:
            return bool(self.ipc("get_property", "pause", timeout=1.0))
        except IpcError:
            return None

    @staticmethod
    def _radio_kind_ru(e: dict) -> str:
        if e.get("vein") in recommendations.SIMILARITY_PROVIDERS:
            return recommendations.SIMILARITY_PROVIDERS[e["vein"]]
        if e.get("vein") == "listenbrainz":
            return "ListenBrainz"
        if e.get("vein") == LIBRARY_VEIN:
            return "библиотека"
        if e.get("vein") == "fallback":
            return "запасной план"
        if e.get("vein") == "courage":
            return "жила смелости"
        return "любимое" if e.get("radio") == "liked" else "исследование"

    def _week_line(self, vs: dict | None, t: float) -> str:
        """1.6.5: одна короткая строка про правило недели: сколько разных дорожек в окне 7 суток
        и сколько новых кандидатов (прошли все правила) нашёл последний подбор радио."""
        n = radio.week_tracks(self.load_history(), t)
        last = (vs or {}).get("last")
        if last and "fresh" in last:
            m = f"новых кандидатов {last['fresh']} (подбор в {hhmm(last['at'])}" + \
                (f", повторов отброшено {last['dupes']})" if last.get("dupes") else ")")
        else:
            m = "новых кандидатов — подбора ещё не было"
        return f"В окне недели {n} {plural(n, 'дорожка', 'дорожки', 'дорожек')}, {m}."

    def status(self) -> tuple[bool, str]:
        orphan = self.reconcile()       # 1.5.1: наш mpv без присмотра — подхватить или остановить
        if orphan and self.alive():
            self.ensure_watcher()
        st = self.load()
        t = self.clock()
        now = st["now"]
        pids = self.pids()
        lines = [orphan] if orphan else []
        mi = self.voice_mode(st)
        if mi["problem"]:
            # 1.6.0: первой строкой — режим чата узнать не из чего
            lines.insert(0, f"Внимание: {mi['problem']} ({self.mode_file}) — пауза на голосовой разговор "
                            f"работает только вручную (music_voice_mode on|off)" +
                         (f"; сейчас включена вручную." if mi["source"] == "manual" else "."))
        if now and pids:
            props = {}
            for p in ("time-pos", "duration", "pause", "volume"):
                try:
                    props[p] = self.ipc("get_property", p, timeout=1.0)
                except IpcError:
                    props[p] = None
            word = "На паузе" if props["pause"] else "Играет"
            dur = props["duration"] if props["duration"] is not None else now.get("duration")
            lines.append(f"{word}: «{display(now)}» — {fmt_dur(props['time-pos'])} из {fmt_dur(dur)}, "
                         f"{'по кругу' if now.get('loop') else 'один раз'}.")
            sess = float(st["session_at"] or now.get("started_at") or t)
            lines.append(f"Музыка идёт {max(0, int((t - sess) // 60))} мин (с {hhmm(sess)}); "
                         f"эта дорожка с {hhmm(float(now.get('started_at') or t))}.")
            stream = self.stream_present()
            lines.append(f"Процесс mpv жив (pid {pids[0]}); звук в PipeWire: {'есть' if stream else 'НЕТ'}.")
            if props["volume"] is not None:
                try:
                    lines.append(f"Громкость сейчас {int(round(float(props['volume'])))} (сохранённая {st['volume']}, "
                                 f"предел {MAX_VOLUME}).")
                except (TypeError, ValueError):
                    pass
            if st["paused_by"] == "recording":
                lines.append("Пауза из-за записи экрана — после неё продолжу сама.")
            elif st["paused_by"] == "heather" and props["pause"]:
                lines.append("Пауза ручная — сама не продолжу.")
            elif st["paused_by"] == "voice" and st["voice_pause"]:
                lines.append(f"Пауза на голосовой разговор с {hhmm(st['voice_pause']['at'])} — продолжу "
                             f"сама, когда он кончится.")
            if st["voice_ducked"] and not props["pause"]:
                lines.append(f"Музыка приглушена на мой голос: громкость {self._num(self._eff_volume(st))} "
                             f"вместо {st['volume']}, вернётся, когда замолчу.")
            if now.get("why"):
                lines.append(f"Включала, потому что: {clean(now['why'], 200)}.")
            if st["sleep_at"]:
                s_at = float(st["sleep_at"])
                lines.append(f"Таймер сна: остановлю в {hhmm(s_at)} (через {max(0, int((s_at - t + 59) // 60))} мин).")
            else:
                # 1.7.1: предела по времени нет — играет, пока не остановят
                lines.append("Таймера сна нет: сама по времени не остановлю.")
        else:
            if now:
                lines.append(f"Не играет: процесс mpv завершился (была «{display(now)}»).")
            else:
                lines.append("Ничего не играет.")
            last = now or st["last"]
            if last and not now:
                lines.append(f"Последней играла «{display(last)}».")
            lines.append(f"Громкость для следующего запуска: {st['volume']} (предел {MAX_VOLUME}).")
        playing = bool(now and pids)
        if st["radio"]:
            nxt = "исследование" if st["radio_n"] % radio.EXPLORE_EVERY == radio.EXPLORE_EVERY - 1 \
                else "из любимых"
            if not playing:
                if st["autoplay"]:
                    lines.append("Радио ждёт подходящую дорожку и продолжит автоматически.")
                else:
                    lines.append("Радио включено. Начать — music_play или music_next.")
            elif now.get("loop"):
                lines.append("Радио включено, но текущая на повторе — снять повтор: music_autoplay(on=true).")
            else:
                n_radio = sum(1 for e in st["queue"] if e.get("radio"))
                lines.append(f"Радио включено: подобрано {st['radio_n']}, следующая подборка будет {nxt}. "
                             f"Готово {fmt_dur(self._ready_seconds(st['queue']))} из "
                             f"{RADIO_BUFFER_SECONDS // 60} мин запаса. Треков радио: {n_radio}, "
                             f"скачано {self._radio_ready(st)}.")
                if self._similarity_trial():
                    lines.append(f"Отдельный резерв: {len(self.load_starters())} скачанных треков.")
            if st["radio_fails"]:
                when = f" Следующая попытка после {hhmm(st['radio_retry_at'])}." if st["radio_retry_at"] else ""
                lines.append(f"Неудачных подборов подряд: {st['radio_fails']}.{when}")
            # 1.6.3: какая жила пробовалась и почему отброшена — одной строкой, главное сначала
            vs = self.load_veins()
            if vs["last"] and 0 <= t - vs["last"]["at"] < 24 * 3600:
                lines.append(vs["last"]["text"])
            if vs["veins"]:
                n_dis = sum(1 for v in vs["veins"].values() if v["kind"] == "dislike")
                lines.append(f"Закрытых жил: {len(vs['veins'])} (пустые — на {radio.VEIN_EMPTY_SECONDS // 3600} ч"
                             + (f", после «не зашло» — {n_dis} на сутки" if n_dis else "") + ").")
        lines.append(self._week_line(self.load_veins(), t))     # 1.6.5: правило недели
        q = st["queue"]
        if q:
            items = "; ".join(f"{i}) {clean(e.get('title'), 80)}"
                              + (f" [радио: {self._radio_kind_ru(e)}]" if e.get("radio") else "")
                              for i, e in enumerate(q[:10], 1))
            more = f" … и ещё {len(q) - 10}" if len(q) > 10 else ""
            lines.append(f"Очередь ({len(q)}): {items}{more}.")
            if now and pids and now.get("loop"):
                lines.append("Текущая на повторе — очередь ждёт, переключить: music_next.")
            elif now and pids:
                lines.append("После этой дорожки включу следующую сама.")
        else:
            lines.append("Очередь пуста.")
        dl = self._duck_lines(st)
        lines += dl if playing else dl[:1]          # без музыки — только сама настройка
        if not mi["problem"]:
            lines.append(self._mode_line(mi) + ".")
        if playing and st["voice_hold"] and mi["talk"]:
            lines.append("Музыку продолжили во время разговора по просьбе (force) — до его конца паузы на него нет.")
        if st["note"] and not (orphan and orphan in st["note"]):    # о сироте — уже в начале
            lines.append(clean(st["note"], 300))
        return True, "\n".join(lines)

    # ------------------------------------------------------------ очередь
    def _current_entry(self, st: dict) -> dict | None:
        t = st["now"] if (st["now"] and self.alive()) else st["last"]
        if not t:
            return None
        return {"uid": new_uid(), "title": clean(display(t), 200), "query": t.get("query"),
                "id": t.get("id"), "added": now_iso(self.clock())}

    def queue(self, action, query=None, video_id=None, title=None, repeat=False) -> tuple[bool, str]:
        action = str(action or "show").strip().lower()
        if action == "show":
            st = self.load()
            if not st["queue"]:
                return True, "Очередь пуста."
            lines = [f"{i}) {clean(e.get('title'), 120)}" + (f" — найдено: «{clean(e['found'], 80)}»"
                                                                 if e.get("found") and e.get("found") != e.get("title") else "")
                     + (" [скачана]" if self._cached(e.get("id")) else "")
                     + (" [радио]" if e.get("radio") else "")
                     for i, e in enumerate(st["queue"], 1)]
            return True, f"Очередь ({len(st['queue'])}):\n" + "\n".join(lines)
        try:
            with self._lock():
                st = self.load()
                if action == "clear":
                    n = len(st["queue"])
                    self._radio_drop(st)           # запас радио: с диска тоже
                    st["queue"] = []
                    self.save(st)
                    self._publish_locked(st)
                    self.log("queue clear", str(n))
                    return True, ((f"Очередь очищена (было {n})." if n else "Очередь и так пуста.") +
                                  (" Радио включено — запас подберу заново." if st["radio"] and n else ""))
                if action != "add":
                    return False, "action — add, show или clear."
                if len(st["queue"]) >= QUEUE_MAX:
                    return False, f"В очереди уже {QUEUE_MAX} — больше не добавляю."
                if (query is None or not str(query).strip()) and (video_id is None or not str(video_id).strip()):
                    entry = self._current_entry(st)
                    if not entry:
                        return False, "Что добавить? Нужно query или video_id (ничего не играет, текущую взять неоткуда)."
                else:
                    entry = self._entry(query, video_id, title)
                    refusal = self._repeat_refusal(entry, repeat)
                    if refusal:
                        return False, refusal
                # заказанное хозяином или Хизер играет раньше радио: встаёт перед его дорожками
                pos = next((i for i, e in enumerate(st["queue"]) if e.get("radio")), len(st["queue"]))
                st["queue"].insert(pos, entry)
                before_radio = pos < len(st["queue"]) - 1
                dropped = self._radio_tidy(st) if st["radio"] else []
                self.save(st)
                self._publish_locked(st)
                playing = self.alive()
        except (MusicError, Busy) as e:
            return False, str(e)
        self.log("queue add", entry["title"])
        text = f"Добавила «{entry['title']}» в очередь, она {pos + 1}-я" + \
            (" — перед дорожками радио." if before_radio else ".")
        if dropped:
            text += (f" Из запаса радио убрала {len(dropped)} (с ней исполнитель повторился бы), "
                     f"подберу другие.")
        if not playing:
            text += " Сейчас ничего не играет — начать очередь: music_next."
        elif st["now"] and st["now"].get("loop"):
            text += " Текущая на повторе, поэтому очередь ждёт music_next."
        if playing:
            self.ensure_watcher()          # загрузит заранее
        return True, text

    # ------------------------------------------------------------ плейлисты
    @staticmethod
    def _pl_name(name) -> str:
        n = clean(name, 60)
        if not n:
            raise MusicError("нужно имя плейлиста (до 60 символов)")
        return n

    @staticmethod
    def _pl_find(pls: dict, name: str) -> str | None:
        for k in pls:
            if k.casefold() == name.casefold():
                return k
        return None

    def playlist_save(self, name) -> tuple[bool, str]:
        try:
            name = self._pl_name(name)
            with self._lock():
                st = self.load()
                entries = []
                if st["now"] and self.alive():
                    entries.append(self._current_entry(st))
                entries += st["queue"]
                if not entries:
                    return False, "Нечего сохранять: ничего не играет и очередь пуста."
                t = self.clock()
                items = []
                for e in entries[:PLAYLIST_ENTRIES_MAX]:
                    items.append({"title": clean(e.get("title"), 200), "query": e.get("query"),
                                  "id": e.get("id"), "added": e.get("added") or now_iso(t)})
                pls = self.load_playlists()
                old = self._pl_find(pls, name)
                if old is None and len(pls) >= PLAYLISTS_MAX:
                    return False, f"Плейлистов уже {PLAYLISTS_MAX}; удали ненужный (playlist_delete)."
                created = (pls.pop(old, {}) or {}).get("created") if old else None
                pls[name] = {"created": created or now_iso(t), "updated": now_iso(t), "entries": items}
                write_json(self.f_playlists, {"playlists": pls})
        except (MusicError, Busy) as e:
            return False, str(e)
        self.log("playlist save", f"{name}: {len(items)}")
        return True, (f"{'Перезаписала' if old else 'Сохранила'} плейлист «{name}»: {len(items)} "
                      f"(текущая и очередь). Включить — playlist_play.")

    def playlist_play(self, name, force=False) -> tuple[bool, str]:
        try:
            name = self._pl_name(name)
            pls = self.load_playlists()
            key = self._pl_find(pls, name)
            if key is None:
                return False, f"Плейлиста «{name}» нет. Есть: " + (", ".join(f"«{k}»" for k in pls) or "никаких")
            entries = [e for e in (pls[key].get("entries") or []) if isinstance(e, dict)]
            queue = []
            for e in entries[:QUEUE_MAX]:
                vid = e.get("id") if isinstance(e.get("id"), str) and ID_RE.match(e["id"]) else None
                q = clean(e.get("query"), 200) or None
                if not vid and not q:
                    continue
                queue.append({"uid": new_uid(), "title": clean(e.get("title"), 200) or q or vid,
                              "query": q, "id": vid, "added": e.get("added") or now_iso(self.clock())})
            if not queue:
                return False, f"Плейлист «{key}» пустой."
            refusal = self.preflight(bool(force))
            if refusal:
                return False, refusal
            with self._lock():
                st = self.load()
                replaced = len(st["queue"])
                self._radio_drop(st)               # запас радио уходит с диска; радио доберёт после плейлиста
                st["queue"] = queue
                self.save(st)
        except (MusicError, Busy) as e:
            return False, str(e)
        self.log("playlist play", f"{key}: {len(queue)}")
        ok, text = self.next(force=force, how="play")
        head = f"Плейлист «{key}» ({len(queue)}) в очереди" + (f", прежняя очередь ({replaced}) заменена" if replaced else "")
        return ok, f"{head}. {text}"

    def playlist_list(self) -> tuple[bool, str]:
        pls = self.load_playlists()
        if not pls:
            return True, "Плейлистов пока нет. Сохранить текущую и очередь — playlist_save(name)."
        lines = [f"«{k}» — {len(v.get('entries') or [])} (обновлён {ru_date(v.get('updated'))}): " +
                 ", ".join(clean(e.get("title"), 50) for e in (v.get("entries") or [])[:5]
                           if isinstance(e, dict)) +
                 (" …" if len(v.get("entries") or []) > 5 else "")
                 for k, v in pls.items() if isinstance(v, dict)]
        return True, "Плейлисты:\n" + "\n".join(lines)

    def playlist_delete(self, name) -> tuple[bool, str]:
        try:
            name = self._pl_name(name)
            with self._lock():
                pls = self.load_playlists()
                key = self._pl_find(pls, name)
                if key is None:
                    return False, f"Плейлиста «{name}» нет."
                del pls[key]
                write_json(self.f_playlists, {"playlists": pls})
        except (MusicError, Busy) as e:
            return False, str(e)
        self.log("playlist delete", key)
        return True, f"Удалила плейлист «{key}»."

    @staticmethod
    def _words(v, limit: int = CONTEXT_TAGS_MAX) -> list[str]:
        """Метки из списка или строки через запятую: без управляющих символов, до 40 знаков."""
        if isinstance(v, str):
            v = v.split(",")
        if not isinstance(v, list):
            return []
        out = []
        for x in v:
            x = prefs.ctx_tag_key(clean(x, 40))
            if x and x not in out:
                out.append(x)
        return out[:limit]

    def _parse_context(self, text, t: float) -> dict:
        """context у music_build_playlist: «сейчас» (по умолчанию), «утро|день|вечер|ночь»,
        «работа», «выходной|будни», «сон», остальное — метки контекста."""
        words = self._words(text, 12)
        if not words or words == ["сейчас"]:
            return self.context_now(t)
        ctx = prefs.snapshot(t)
        rest = []
        parts = {"утро": "morning", "день": "day", "днём": "day", "вечер": "evening", "ночь": "night",
                 "ночью": "night", "утром": "morning", "вечером": "evening"}
        for w in words:
            if w in parts:
                ctx["daypart"] = parts[w]
            elif w in ("выходной", "выходные"):
                ctx["weekend"] = True
            elif w in ("будни", "будний"):
                ctx["weekend"] = False
            elif w in ("сон", "перед сном", "засыпать"):
                ctx["sleep"] = True
                rest.append(w)
            elif w != "сейчас":
                rest.append(w)
        ctx["tags"] = rest[:CONTEXT_TAGS_MAX]
        if "work" in prefs.activity_from_tags(rest):
            ctx["activity"] = "work"
        return ctx

    def set_context(self, tags=None, note=None, ttl_minutes=None, clear=False) -> tuple[bool, str]:
        """music_context: Хизер сама сообщает контекст (из разговора и своих знаний)."""
        t = self.clock()
        if clear is True or (isinstance(clear, str) and clear.strip().lower() in ("true", "1", "да")):
            try:
                with self._lock():
                    had = self.load_context() is not None
                    try:
                        os.unlink(self.f_context)
                    except FileNotFoundError:
                        pass
                    n = self._radio_refresh_locked() if had else None
            except (Busy, OSError) as e:
                return False, f"Не получилось снять контекст: {clean(e, 120)}"
            self.log("context", "снят")
            return True, ("Контекст снят." + self._refresh_text(n)) if had else "Контекста и так не было."
        words = self._words(tags)
        if not words:
            c = self.load_context()
            if c:
                return True, (f"Сейчас контекст: «{', '.join(c['tags'])}»" +
                              (f" ({c['note']})" if c["note"] else "") + f", действует до {hhmm(c['until'])}. "
                              "Чтобы сменить — music_context(tags=[…]), снять — clear=true.")
            return False, "Нужны tags — коротко, что сейчас происходит («работа над постом», «перед сном»)."
        try:
            ttl = CONTEXT_TTL_DEFAULT if ttl_minutes is None else int(ttl_minutes)
        except (TypeError, ValueError):
            return False, f"ttl_minutes — целое число минут от 10 до {CONTEXT_TTL_MAX}."
        if not 10 <= ttl <= CONTEXT_TTL_MAX:
            return False, f"ttl_minutes — от 10 до {CONTEXT_TTL_MAX} минут."
        rec = {"tags": words, "note": clean(note, 200) or None, "set_at": t, "until": t + ttl * 60}
        try:
            with self._lock():
                write_json(self.f_context, rec)
                n = self._radio_refresh_locked()
        except (Busy, OSError) as e:
            return False, f"Не получилось запомнить контекст: {clean(e, 120)}"
        self.log("context", f"{', '.join(words)} до {hhmm(t + ttl * 60)}")
        music = prefs.ctx_music_tags(words)
        return True, (f"Контекст «{', '.join(words)}» запомнила до {hhmm(t + ttl * 60)} ({ttl} мин). Радио и "
                      f"плейлисты подбирают с его учётом" +
                      (f": ближе к {', '.join(music[:4])}" if music else "") +
                      ". Правила разнообразия не меняются." + self._refresh_text(n))

    def _radio_refresh_locked(self) -> int | None:
        """Под замком: контекст сменился — запас радио подобран под прежний. Его дорожки уходят из
        очереди (и с диска), идущий подбор отменяется (новое поколение), новый начинается сразу.
        Ручные записи не трогаются. → сколько убрано или None, если радио выключено."""
        st = self.load()
        if not st["radio"]:
            return None
        removed = self._radio_drop(st)
        st["radio_epoch"] += 1
        st["radio_retry_at"] = None
        self.save(st)
        self._publish_locked(st)
        if st["autoplay"] and st["now"]:
            self.ensure_watcher()        # подберёт заново (если сторож уже жив — ничего не делает)
        return len(removed)

    @staticmethod
    def _refresh_text(n: int | None) -> str:
        if n is None:
            return ""
        return (f" Запас радио ({n}) убрала — подберу заново под новый контекст." if n else
                " Радио подбирает уже под новый контекст.")

    def build_playlist(self, name, count=None, mood=None, context=None) -> tuple[bool, str]:
        """music_build_playlist: подобрать дорожки по весам и контексту с теми же жёсткими
        правилами разнообразия, что у радио, и сохранить. Ничего не скачивает и не включает."""
        try:
            name = self._pl_name(name)
        except MusicError as e:
            return False, str(e)
        try:
            n_want = PL_DEFAULT if count is None else int(count)
        except (TypeError, ValueError):
            return False, f"count — число от 3 до {PL_MAX}."
        if not 3 <= n_want <= PL_MAX:
            return False, f"count — от 3 до {PL_MAX}."
        if self.recording():
            return False, "Идёт запись экрана — подбор подождёт её конца (в сеть и в поиск сейчас не хожу)."
        t = self.clock()
        mood_words = self._words(mood)
        mood_tags = prefs.ctx_music_tags(mood_words)
        ctx = self._parse_context(context, t)
        taste = self.load_taste()
        pf = prefs.Prefs(taste, t, ctx, extra_tags=mood_tags)
        comp = self.compilation_keys()
        probe = radio.Context(taste, [], [], t, compilation_keys=comp, singles=True)
        if not probe.liked and not pf.prefer:
            return False, ("Подбирать не от чего: в taste.json нет понравившихся исполнителей без «не зашло», "
                           "и mood не задан. Сначала music_like по его реакции или mood=«…».")
        pls = self.load_playlists()
        if self._pl_find(pls, name) is None and len(pls) >= PLAYLISTS_MAX:
            return False, f"Плейлистов уже {PLAYLISTS_MAX}; удали ненужный (playlist_delete)."
        cache: dict = {}
        budget = {"left": PL_SEARCHES}
        deadline = time.monotonic() + PL_SECONDS
        errors: list[str] = []

        def search(q):
            k = q.casefold()
            if k not in cache:
                if budget["left"] <= 0 or time.monotonic() > deadline:
                    raise MusicError("лимит поисков на плейлист")
                budget["left"] -= 1
                cache[k] = self.search(q)
            return cache[k]

        history = self.load_history()
        titles, explore_max = self.title_rules()      # 1.5.1: без безликих подборок и уроков
        rejected = ""
        n, triple, picks, misses = 0, [], [], 0
        while len(picks) < n_want and misses < 3:
            sim = radio.Context(taste, history, [], t, radio_n=n, triple_liked=triple, prefs=pf,
                                titles=titles, explore_max_seconds=explore_max, log=self.filter_log,
                                compilation_keys=comp, singles=True)
            c = next(iter(sim.candidates(search, RADIO_SEARCHES, errors)), None)
            rejected = sim.rejected_text() or rejected
            if c is None:
                misses += 1
                n += 1               # другой вид слота (любимое ↔ исследование)
                triple = []
                if budget["left"] <= 0 or time.monotonic() > deadline:
                    break
                continue
            misses = 0
            picks.append(c)
            # в историю «как будто сыграла» — правила разнообразия считают и уже выбранное
            history.append({"t": t, "id": c["id"], "title": c["title"], "artist": c["artist"],
                            "source": "radio"})
            n, triple = radio.advance_counters(n, triple, c)
        if not picks:
            why = "; ".join(e for e in errors[-3:] if "лимит" not in e) or "ничего подходящего в выдаче"
            if rejected:
                why = f"фильтр не ослабляю, {rejected}. {why}"
            return False, f"Плейлист не собрался: {clean(why, 400)}"
        items = [{"title": clean(c["title"], 200), "query": clean(c.get("query"), 200) or None,
                  "id": c["id"], "artist": clean(c["artist"], 100), "added": now_iso(t)} for c in picks]
        try:
            with self._lock():
                pls = self.load_playlists()
                old = self._pl_find(pls, name)
                if old is None and len(pls) >= PLAYLISTS_MAX:
                    return False, f"Плейлистов уже {PLAYLISTS_MAX}; удали ненужный (playlist_delete)."
                created = (pls.pop(old, {}) or {}).get("created") if old else None
                pls[name] = {"created": created or now_iso(t), "updated": now_iso(t), "entries": items,
                             "built": {"mood": mood_words, "context": prefs.describe(ctx)}}
                write_json(self.f_playlists, {"playlists": pls})
        except Busy as e:
            return False, str(e)
        self.log("playlist build", f"{name}: {len(items)} ({prefs.describe(ctx)})")
        kinds = {"liked": "любимое", "explore": "исследование"}
        lines = [f"{i}) {display(c)} ({fmt_dur(c.get('duration'))}) [{kinds.get(c['kind'], c['kind'])}]"
                 for i, c in enumerate(picks, 1)]
        head = (f"{'Пересобрала' if old else 'Собрала'} плейлист «{name}»: {len(picks)} из {n_want}. "
                f"Контекст: {prefs.describe(ctx)}" + (f"; настроение: {', '.join(mood_words)}" if mood_words else "")
                + ("" if pf.enough else (f"; данных в этом контексте мало — подсказка «{pf.hint_name}»"
                                         if pf.hint_name else "; данных в этом контексте мало — по общим весам"))
                + ". Один исполнитель — не больше 2 подряд и 3 из 12, без «не зашло». Не включала: "
                  "запустить — playlist_play.")
        if len(picks) < n_want:
            head += " Меньше, чем просили: кончились подходящие варианты или лимит поисков."
            if rejected:
                head += f" Фильтр названий не ослаблен: {clean(rejected, 200)}."
        return True, head + "\n" + "\n".join(lines)

    # ------------------------------------------------------------ вкус
    def _mark(self, kind: str, note, tags, scope: str = "track") -> tuple[bool, str]:
        st = self.load()
        playing = bool(st["now"]) and self.alive()
        t = st["now"] if playing else st["last"]
        if not t:
            return False, "Не знаю, о какой дорожке: сейчас ничего не играет и раньше не играло."
        if isinstance(tags, str):
            tags = [tags]
        tags = [clean(x, 30) for x in (tags or []) if clean(x, 30)][:5] if isinstance(tags, list) else []
        tags_source = "user" if tags else "selection"
        if not tags and isinstance(t.get("tags"), list):      # метки, по которым её подобрало радио
            tags = [clean(x, 30) for x in t["tags"] if clean(x, 30)][:5]
        when = self.clock()
        ctx = self.context_now(when, st)                      # контекст на момент сигнала
        # 1.7.0: канал-подборка («Relaxing Game Music») исполнителем не становится — сигнал
        # остаётся на дорожке и метках, имя канала — в channel
        raw_artist = clean(source_artist(t.get("title"), clean(t.get("artist"), 100)), 100)
        artist = self.taste_artist(t.get("title"), t.get("artist"))
        if scope == "artist" and not artist:
            return False, "Исполнитель записи неизвестен. Можно отметить сам трек."
        rec = {**{k: t[k] for k in (*RECORDING_FIELDS, *RECOMMENDATION_FIELDS, "duration", "started_at", "vein")
                  if t.get(k) is not None},
               "title": clean(t.get("title"), 200),
               "artist": artist,
               "id": t.get("id"), "query": t.get("query"), "note": clean(note, 300),
               "tags": tags, "tags_source": tags_source, "date": time.strftime("%Y-%m-%d", time.localtime(when)),
               "t": when, "ctx": ctx}
        if kind == "dislikes":
            rec["scope"] = scope
        if raw_artist and not artist:
            rec["channel"] = raw_artist
        try:
            with self._lock():
                d = self.load_taste()
                for k in ("likes", "dislikes"):
                    d[k] = [x for x in d[k] if not same_track(x, rec)]
                d[kind].append(rec)
                d[kind] = d[kind][-TASTE_MAX:]
                write_json(self.f_taste, d)
                st = self.load()
                dropped = []
                if kind == "dislikes" and st["radio"]:
                    dropped = self._radio_tidy(st)
                if self._radio_reorder(st, d, when, ctx) or dropped:
                    self.save(st)
                self._publish_locked(st)               # my_signal в now.json
        except Busy as e:
            return False, str(e)
        self.log(kind[:-1], display(rec) + (f" — {rec['note']}" if rec["note"] else ""))
        word = "понравилась" if kind == "likes" else "не зашла"
        text = (f"Запомнила: хозяину {word} «{display(rec)}»" + (f" («{rec['note']}»)" if rec["note"] else "")
                + f". Контекст: {prefs.describe(ctx)}.")
        if kind == "dislikes":
            text += f" Исполнителя «{artist}» исключила из радио." if scope == "artist" else \
                " Из радио исключила эту запись."
        if dropped:
            text += f" Из запаса радио убрала {len(dropped)} — подберу другие."
            if st["autoplay"] and st["now"]:
                self.ensure_watcher()
        if not playing:
            text += " (Это последняя игравшая — сейчас ничего не играет.)"
        elif kind == "dislikes":
            text += " Переключить — music_next, выключить — music_stop."
        return True, text

    def like(self, note=None, tags=None) -> tuple[bool, str]:
        return self._mark("likes", note, tags)

    def dislike(self, note=None, tags=None, scope="track") -> tuple[bool, str]:
        if scope not in ("track", "artist"):
            return False, "scope — track (запись) или artist (весь исполнитель)."
        return self._mark("dislikes", note, tags, scope)

    def taste(self) -> tuple[bool, str]:
        d = self.load_taste()
        likes, dislikes = d["likes"], d["dislikes"]

        def top(items, key) -> str:
            c = Counter()
            names = {}
            for x in items:
                vals = x.get(key) if key == "tags" else [x.get(key)]
                for v in vals or []:
                    v = clean(v, 60)
                    if v:
                        c[v.casefold()] += 1
                        names.setdefault(v.casefold(), v)
            return ", ".join(f"{names[k]} ({n})" for k, n in c.most_common(5))

        def recent(items) -> str:
            return "; ".join(f"{display(x)} ({ru_date(x.get('date'))}"
                             + (f", «{clean(x.get('note'), 80)}»" if x.get("note") else "") + ")"
                             for x in reversed(items[-5:]))

        lines = []
        if likes:
            lines.append(f"Нравится: {len(likes)}.")
            a, g = top(likes, "artist"), top(likes, "tags")
            if a:
                lines.append(f"Исполнители, которые заходят: {a}.")
            if g:
                lines.append(f"Жанры и настроения из пометок: {g}.")
            lines.append(f"Последние лайки: {recent(likes)}.")
        else:
            lines.append("Лайков пока нет.")
        if dislikes:
            lines.append(f"Не заходит: {len(dislikes)} — {recent(dislikes)}.")
            g = top(dislikes, "tags")
            if g:
                lines.append(f"Пометки у того, что не зашло: {g}.")
        else:
            lines.append("Того, что не зашло, пока нет.")
        lines += self._taste_weights(d)
        history = self.load_history()
        n, sh = radio.shares(history)
        if n:
            lines.append(f"Исполнители за последние {n} дорожек: " +
                         ", ".join(f"{clean(a, 60)} — {round(100 * k / n)} %" for a, k in sh[:6]) +
                         (f" и ещё {len(sh) - 6}" if len(sh) > 6 else "") + ".")
            top_name, top_n = sh[0]
            if top_n / n > radio.SHARE_WARN:
                lines.append(f"Внимание: «{clean(top_name, 60)}» — {round(100 * top_n / n)} % последних {n} "
                             f"(больше {round(100 * radio.SHARE_WARN)} %). Хозяин просил не заводить на "
                             f"одного исполнителя — разбавь другими.")
        else:
            lines.append("Истории прослушиваний пока нет (ведётся с версии 1.1.0).")
        # 1.6.5: доля повторов за неделю — из последних 50 прослушиваний за 7 суток
        wn, dupes = radio.repeat_share(history, self.clock())
        if wn:
            lines.append(f"Повторы за неделю: {dupes} из последних {wn} прослушиваний "
                         f"({round(100 * dupes / wn)} %) — та же дорожка уже звучала за 7 суток до этого"
                         ".")
        rn, radio_dupes = radio.repeat_share(history, self.clock(), source="radio")
        if rn:
            lines.append(f"Радио за неделю: {radio_dupes} повторов из {rn} последних запусков.")
        genres = self._radio_preferences(d, history, self.clock(), None).avoided_genres
        if genres:
            lines.append(f"Радио пропускает подтверждённые дизлайками жанры: {', '.join(sorted(genres))}.")
        skipped = [fraction for e in (d.get("events") or []) if isinstance(e, dict) and e.get("source") == "radio"
                   and e.get("kind") == "skip" and (fraction := prefs.listened_fraction(e)) is not None][-50:]
        if skipped:
            early = sum(fraction <= 0.25 for fraction in skipped)
            lines.append(f"Ранние пропуски радио (до 25 %): {early} из {len(skipped)} с измеренной долей.")
        return True, "\n".join(lines)

    def _taste_weights(self, d: dict) -> list[str]:
        """music_taste: веса сейчас (с затуханием), по контекстам и последние сдвиги."""
        t = self.clock()
        sigs = prefs.signals(d)
        if not sigs:
            return []
        out = []

        def fmt(w: dict, names: dict, k: int = 5) -> str:
            top = [(key, v) for key, v in sorted(w.items(), key=lambda p: -p[1]) if abs(v) >= 0.05][:k]
            return ", ".join(f"{clean(names.get(key, key), 40)} {v:+.1f}" for key, v in top)

        names = {s["key"]: s["name"] for s in sigs if s["key"] and s["name"]}
        a, g = prefs.weights(sigs, t)
        out.append(f"Веса сейчас для контекста (затухание {int(prefs.HALF_LIFE_DAYS)} дней, потолок ±{prefs.ARTIST_CAP:g}): "
                   f"исполнители — {fmt(a, names) or 'нет'}; метки — {fmt(g, {}) or 'нет'}.")
        for label, probe in (("ночью", {"daypart": "night"}), ("днём", {"daypart": "day"}),
                             ("под работу", {"activity": "work"})):
            m = [s for s in sigs if prefs.matches(s["ctx"], probe)]
            if not m:
                out.append(f"{label.capitalize()}: сигналов пока нет.")
                continue
            ca, cg = prefs.weights(m, t)
            enough = "" if len(m) >= prefs.CTX_MIN else " (мало, пока по общим весам)"
            out.append(f"{label.capitalize()} ({len(m)} сигн.{enough}): {fmt(ca, names, 3) or '—'}"
                       + (f"; метки — {fmt(cg, {}, 3)}" if cg else "") + ".")
        sh = prefs.shifts(d, 5)
        if sh:
            out.append("Последние сдвиги (базовые оценки радио): " + "; ".join(sh) + ".")
        c = self.load_context()
        if c:
            out.append(f"Контекст от тебя: «{', '.join(c['tags'])}» до {hhmm(c['until'])}.")
        return out

    # ------------------------------------------------------------ сон
    def sleep(self, minutes) -> tuple[bool, str]:
        try:
            m = int(minutes)
        except (TypeError, ValueError):
            return False, f"minutes — целое число от 1 до {SLEEP_MAX_MIN} (0 — снять таймер)."
        if not 0 <= m <= SLEEP_MAX_MIN:
            return False, f"minutes — от 1 до {SLEEP_MAX_MIN} (0 — снять таймер)."
        t = self.clock()
        try:
            with self._lock():
                st = self.load()
                if m == 0:
                    had = bool(st["sleep_at"])
                    st["sleep_at"] = None
                    self.save(st)
                    self._publish_locked(st)
                    return True, "Таймер сна снят." if had else "Таймера сна и не было."
                if not (st["now"] and self.alive()):
                    return False, "Ничего не играет — таймер сна не нужен."
                st["sleep_at"] = t + m * 60
                self.save(st)
                self._publish_locked(st)
        except Busy as e:
            return False, str(e)
        self.ensure_watcher()
        self.log("sleep", f"{m} мин")
        return True, f"Остановлю музыку в {hhmm(t + m * 60)} (через {m} мин), с плавным затуханием."


# ====================================================================== точка входа сторожа
def main(argv: list[str]) -> int:
    if len(argv) >= 1 and argv[0] == "watch":
        state_dir, music_dir, mode_file, voice_arg = STATE_DIR, MUSIC_DIR, MODE_FILE, VOICE_ARG
        desk_watch = True
        it = iter(argv[1:])
        for a in it:
            if a == "--state-dir":
                state_dir = Path(next(it))
            elif a == "--music-dir":
                music_dir = Path(next(it))
            elif a == "--mode-file":
                mode_file = Path(next(it))
            elif a == "--voice-arg":
                voice_arg = next(it)
            elif a == "--no-desk":
                desk_watch = False
        Player(state_dir=state_dir, music_dir=music_dir, desk_watch=desk_watch, catalog_advisor=advise_catalog_match,
               app_probe=None if desk_watch else (lambda: None), mode_file=mode_file,
               voice_arg=voice_arg).watch()
        return 0
    if len(argv) >= 1 and argv[0] == "prepare":      # 1.10.0: пополнить стартовый запас в тишине
        kw: dict = {}
        it = iter(argv[1:])
        for a in it:
            if a == "--state-dir":
                kw["state_dir"] = Path(next(it))
            elif a == "--music-dir":
                kw["music_dir"] = Path(next(it))
            elif a == "--mode-file":
                kw["mode_file"] = Path(next(it))
            elif a == "--voice-arg":
                kw["voice_arg"] = next(it)
        p = Player(desk_watch=False, app_probe=lambda: None, spawn_watcher=False, **kw)
        fd = os.open(p.state_dir / "prepare.lock", os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return 0                                 # уже пополняет другой процесс
        print(p.prepare())
        return 0
    print("использование: player.py watch|prepare [--state-dir D] [--music-dir D]", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
