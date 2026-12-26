"""Уши Хизер: звук компьютера и микрофон — только по явному вызову.

  listen_system — записать звук системы (monitor-источник дефолтного выхода PipeWire),
                  распознать локальным whisper, вернуть текст с разметкой времени;
  listen_mic    — то же с дефолтного микрофона (если хозяин не выключил mic_enabled);
  now_playing   — без записи: что играет (MPRIS) и какие приложения звучат (PipeWire);
  status        — флаг микрофона, когда слушала, сколько ждать до следующего раза.

Правила, зашитые в код:
  * одно прослушивание за раз (flock) и не чаще раза в 5 минут — общий лимит на систему и
    микрофон; секунды записи ограничены (система ≤ 120, микрофон ≤ 60);
  * пока идёт запись экрана (wf-recorder) — ничего не слушает и не распознаёт;
  * тишина и ровный шум определяются здесь же, без whisper; whisper — с nice -n 19,
    отдельным процессом (модель освобождается вместе с процессом), модель по свободной
    видеопамяти;
  * запись — во временный файл в tmp/ (0600), удаляется сразу после распознавания;
    текст на диск не пишется; похожее на пароли, ключи, токены и номера карт — скрывается;
  * журнал (state/journal.json, state/mic.log) — только время, счётчики и исход, без слов.
"""

from __future__ import annotations

import array
import contextlib
import fcntl
import json
import math
import os
import re
import secrets
import select
import signal
import subprocess
import sys
import time
import wave
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
RATE = 16000                       # 16 кГц, моно, 16 бит — то, что ест whisper
SYSTEM_DEFAULT, SYSTEM_MAX = 30, 120
MIC_DEFAULT, MIC_MAX = 15, 60
MIN_SECONDS = 2
COOLDOWN = 300                     # общий лимит: одно прослушивание в 5 минут
VRAM_LARGE_MIB = 3072              # меньше ~3 ГБ свободной видеопамяти — large-v3 не берём
VRAM_MEDIUM_MIB = 1800             # меньше — на процессор
SILENCE_DB = -60.0                 # громкость (95-й перцентиль) ниже — тишина
NOISE_SPREAD_DB = 6.0              # микрофон: разброс громкости меньше — ровный шум, не речь
VAD_SYSTEM, VAD_MIC = 0.5, 0.6     # порог Silero VAD; для микрофона строже
CPU_THREADS = 4
JOURNAL_KEEP = 200
MIC_LOG_KEEP = 1000

WHISPERX_DIR = Path.home() / ".local" / "share" / "heather" / "speech"
DEFAULT_CONFIG = {
    "mic_enabled": True,
    "whisper_python": str(WHISPERX_DIR / ".venv" / "bin" / "python"),
    "hf_hub": str(Path(os.environ.get("HF_HOME") or Path.home() / ".cache" / "huggingface") / "hub"),
}
OWNER_CONFIG = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "heather" / "ears.json"
MODEL_ORDER = ("large-v3", "medium", "small", "base")
SMALLER_MODELS = ("medium", "small", "base")


class EarsError(Exception):
    """Понятная Хизер причина, по которой не получилось."""


# ---------------------------------------------------------------- настройки

def load_config(module_dir: Path = HERE, owner_file: Path | None = None) -> dict:
    """config.json модуля, поверх него — файл хозяина ~/.config/heather/ears.json.

    Оба места Хизер менять не может: modules/ закрыта сторожем, ~/.config — вне её папки.
    Если файл хозяина есть, но испорчен, микрофон считается выключенным (так безопаснее)."""
    owner_file = OWNER_CONFIG if owner_file is None else owner_file
    cfg = dict(DEFAULT_CONFIG)
    for path, owner in ((Path(module_dir) / "config.json", False), (owner_file, True)):
        if not path.exists():
            continue
        try:
            data = json.loads(path.read_text("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("не объект")
        except (OSError, ValueError):
            cfg["mic_enabled"] = False
            cfg["config_error"] = f"{path} не читается — микрофон выключен до исправления"
            continue
        for k in DEFAULT_CONFIG:
            if k in data:
                cfg[k] = data[k]
        if owner:
            cfg["owner_config"] = str(path)
    cfg["mic_enabled"] = cfg.get("mic_enabled") is True and "config_error" not in cfg
    return cfg


# ---------------------------------------------------------------- PipeWire: что куда

def _json_list(text: str) -> list:
    try:
        data = json.loads(text or "[]")
    except ValueError:
        return []
    return data if isinstance(data, list) else []


def pick_default_sink(default_name: str, sinks: list) -> dict | None:
    """Дефолтный выход: по имени из `pactl get-default-sink`; если не нашёлся —
    тот, что сейчас RUNNING; иначе первый."""
    sinks = [s for s in sinks if isinstance(s, dict) and s.get("name")]
    for s in sinks:
        if s["name"] == default_name.strip():
            return s
    for s in sinks:
        if str(s.get("state", "")).upper() == "RUNNING":
            return s
    return sinks[0] if sinks else None


def monitor_of(sink: dict) -> str:
    return str(sink.get("monitor_source") or f"{sink['name']}.monitor")


def pick_default_source(default_name: str, sources: list) -> dict | None:
    """Дефолтный микрофон. Мониторы выходов микрофоном не считаются."""
    # у источника-монитора pactl кладёт имя выхода в monitor_source (или monitor_of_sink)
    mics = [s for s in sources if isinstance(s, dict) and s.get("name")
            and not str(s["name"]).endswith(".monitor")
            and str(s.get("monitor_source") or "n/a") == "n/a"
            and str(s.get("monitor_of_sink") or "n/a") == "n/a"]
    for s in mics:
        if s["name"] == default_name.strip():
            return s
    for s in mics:
        if str(s.get("state", "")).upper() == "RUNNING":
            return s
    return mics[0] if mics else None


def short_name(dev: dict) -> str:
    """«HDMI1», «Mic1» из длинного имени ALSA — или описание устройства."""
    name = str(dev.get("name", ""))
    m = re.search(r"HiFi__([A-Za-z0-9]+)__", name)
    if m:
        return m.group(1)
    return str(dev.get("description") or name)[:60]


# ---------------------------------------------------------------- запись экрана

def screen_recording(runtime_dir: str | None = None, proc: Path = Path("/proc")) -> bool:
    """Идёт ли запись экрана: pid-файл Super+R ($XDG_RUNTIME_DIR/screenrec.pid, как его
    проверяет демон) или любой процесс wf-recorder."""
    runtime_dir = runtime_dir or os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    try:
        pid = (Path(runtime_dir) / "screenrec.pid").read_text().split()[0]
        if (proc / pid / "comm").read_text().strip() == "wf-recorder":
            return True
    except (OSError, IndexError):
        pass
    try:
        for d in proc.iterdir():
            if d.name.isdigit():
                try:
                    if (d / "comm").read_text().strip() == "wf-recorder":
                        return True
                except OSError:
                    continue
    except OSError:
        pass
    return False


# ---------------------------------------------------------------- громкость без whisper

@dataclass
class Levels:
    seconds: float
    p10: float
    p50: float
    p95: float
    peak: float

    @property
    def spread(self) -> float:
        return self.p95 - self.p10


def _db(rms: float) -> float:
    return 20 * math.log10(rms / 32768.0) if rms > 0 else -100.0


def levels(pcm: bytes, frame_ms: int = 30) -> Levels:
    """Громкость по кадрам 30 мс в dBFS: перцентили и пик."""
    a = array.array("h")
    a.frombytes(pcm[: len(pcm) - len(pcm) % 2])
    if sys.byteorder != "little":
        a.byteswap()
    n = RATE * frame_ms // 1000
    frames = []
    for i in range(0, len(a) - n + 1, n):
        f = a[i:i + n]
        frames.append(_db(math.sqrt(math.sumprod(f, f) / n)))
    if not frames:
        return Levels(0.0, -100.0, -100.0, -100.0, -100.0)
    frames.sort()

    def pct(p: float) -> float:
        return frames[min(len(frames) - 1, int(p * (len(frames) - 1) + 0.5))]

    peak = max((abs(x) for x in a), default=0)
    return Levels(len(a) / RATE, pct(0.10), pct(0.50), pct(0.95), _db(float(peak)))


# ---------------------------------------------------------------- выбор модели

@dataclass
class ModelChoice:
    name: str
    path: str
    device: str
    compute: str
    note: str = ""
    cpu_name: str = ""
    cpu_path: str = ""


def find_models(hub: Path) -> dict[str, str]:
    """Скачанные модели faster-whisper (Systran/faster-whisper-*) → путь к снимку."""
    out = {}
    for name in MODEL_ORDER:
        snaps = Path(hub) / f"models--Systran--faster-whisper-{name}" / "snapshots"
        try:
            for snap in sorted(snaps.iterdir(), reverse=True):
                if (snap / "model.bin").is_file():
                    out[name] = str(snap)
                    break
        except OSError:
            continue
    return out


def choose_model(free_mib: int | None, models: dict[str, str]) -> ModelChoice | None:
    """large-v3 на видеокарте, если свободно ≥ 3 ГБ; иначе модель поменьше на видеокарте;
    при совсем занятой видеокарте — процессор, int8."""
    smaller = next((m for m in SMALLER_MODELS if m in models), "")
    gb = f"{free_mib / 1024:.1f}" if free_mib is not None else "?"
    if free_mib is not None and free_mib >= VRAM_LARGE_MIB and "large-v3" in models:
        return ModelChoice("large-v3", models["large-v3"], "cuda", "int8_float16",
                           cpu_name=smaller, cpu_path=models.get(smaller, ""))
    if free_mib is not None and free_mib >= VRAM_MEDIUM_MIB and smaller:
        why = (f"свободно {gb} ГБ видеопамяти (меньше 3)" if free_mib < VRAM_LARGE_MIB
               else "large-v3 не скачана")
        return ModelChoice(smaller, models[smaller], "cuda", "int8_float16",
                           note=f"{why} — распознавала моделью {smaller} вместо large-v3.",
                           cpu_name=smaller, cpu_path=models[smaller])
    cpu = smaller or ("large-v3" if "large-v3" in models else "")
    if not cpu:
        return None
    why = ("видеокарта недоступна" if free_mib is None
           else f"видеокарта занята (свободно {gb} ГБ)")
    return ModelChoice(cpu, models[cpu], "cpu", "int8",
                       note=f"{why} — распознавала на процессоре моделью {cpu} (int8), "
                            "это медленнее и чуть менее точно.")


# ---------------------------------------------------------------- чистка распознанного

ALWAYS_DROP = re.compile(
    r"(субтитр|dimatorzok|синецк|егоров|amara\.org|продолжение следует|корректор|"
    r"subtitles by|transcribed by|www\.\w+\.(?:com|ru))", re.I)
SUSPICIOUS = re.compile(
    r"^[\W_]*(?:спасибо за (?:просмотр|внимание)|подписывайтесь(?: на канал)?|ставьте лайки|"
    r"thanks? (?:you )?for watching|thank you|спасибо|до свидания|bye|you|"
    r"music|музыка|аплодисменты|applause|смех|laughter|шум|noise|тишина|silence)?[\W_]*$",
    re.I)


def clean_segments(segments: list, strict: bool) -> list[dict]:
    """Убрать то, что whisper «слышит» в тишине и шуме: титры, «Продолжение следует»,
    зацикленные повторы, сегменты, в которых он сам не уверен. strict — микрофон."""
    out = []
    for s in segments or []:
        if not isinstance(s, dict):
            continue
        text = re.sub(r"\s+", " ", str(s.get("text", ""))).strip()
        if not text or not re.search(r"\w", text):
            continue
        nsp = float(s.get("no_speech_prob", 0) or 0)
        lp = float(s.get("avg_logprob", 0) or 0)
        cr = float(s.get("compression_ratio", 1) or 1)
        if ALWAYS_DROP.search(text) or cr > 2.4:
            continue
        if nsp > 0.6 and lp < -0.7:
            continue
        if strict and (nsp > 0.5 or lp < -1.0):
            continue
        if SUSPICIOUS.match(text) and (strict or nsp > 0.2 or lp < -0.5 or len(segments) == 1):
            continue
        words = re.findall(r"\w+", text.lower())
        if len(words) >= 6 and len(set(words)) / len(words) < 0.35:
            continue                               # «а а а а а а», «да да да да да да»
        out.append({"start": float(s.get("start", 0) or 0), "end": float(s.get("end", 0) or 0),
                    "text": text})
    return out


_HIDDEN = "[скрыто]"
_SECRET_PATTERNS = [
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)", re.S),
    re.compile(r"\beyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]{8,}"),                       # JWT
    re.compile(r"\b(?:sk|pk|rk)-(?:[\w-]{2,12}-)?[A-Za-z0-9_]{16,}"),            # sk-…, sk-ant-…
    re.compile(r"\b(?:ghp|gho|ghs|ghu|ghr|github_pat|glpat|xox[abprs]|hf)_[A-Za-z0-9_]{16,}"),
    re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{30,}"),
    re.compile(r"\b\d{6,12}:AA[A-Za-z0-9_-]{30,}"),                              # токен бота
    re.compile(r"\b[0-9a-fA-F]{32,}\b"),                                         # длинный hex
    re.compile(r"(?<![\w/+])(?=[A-Za-z0-9+/_=-]*\d)(?=[A-Za-z0-9+/_=-]*[A-Za-z])"
               r"[A-Za-z0-9+/_=-]{24,}(?![\w/+])"),                              # длинный токен
]
_CARD = re.compile(r"(?<!\d)(?:\d[ -]?){12,18}\d(?!\d)")
_KEYWORD = re.compile(
    r"(?P<kw>\b(?:пароль|пароля|паролем|password|passwd|passphrase|пин-?код|pin|"
    r"токен|token|api[ _-]?key|ключ(?:ик)?|secret|секрет|cvv|cvc|код(?: подтверждения| из смс)?|"
    r"code|otp)\b)"
    r"(?P<sep>\s*(?:[:=—–-]|\bэто\b|\bis\b|\bтакой\b)?\s*)"
    r"(?P<val>[^\s,;]+)", re.I)
_DIGIT_KEYWORDS = re.compile(r"^(?:пин-?код|pin|cvv|cvc|код.*|code|otp)$", re.I)
_PASSWORD_KEYWORDS = re.compile(r"^(?:пароль|пароля|паролем|password|passwd|passphrase)$", re.I)
_PREPOSITIONS = {"от", "для", "к", "на", "у", "в", "из", "и", "не", "of", "for", "to", "the", "a",
                 "and", "is", "не", "нет", "был", "будет", "есть", "мой", "my"}


def mask_secrets(text: str) -> str:
    """Скрыть всё, что похоже на пароль, ключ, токен, код или номер карты."""
    for p in _SECRET_PATTERNS:
        text = p.sub(_HIDDEN, text)
    text = _CARD.sub(lambda m: "[номер карты скрыт]"
                     if 13 <= len(re.sub(r"\D", "", m.group())) <= 19 else m.group(), text)

    def kw(m: re.Match) -> str:
        val = m.group("val").strip(".!?»\"'")
        word = m.group("kw")
        if not val or val == _HIDDEN.strip("[]") or val.startswith("["):
            return m.group()
        has_sep = bool(m.group("sep").strip())
        if _DIGIT_KEYWORDS.match(word):
            hide = sum(c.isdigit() for c in val) >= 3
        elif _PASSWORD_KEYWORDS.match(word):
            hide = val.lower() not in _PREPOSITIONS
        else:
            hide = (has_sep and val.lower() not in _PREPOSITIONS) or (
                bool(re.search(r"\d", val)) and bool(re.search(r"[A-Za-zА-Яа-я]", val))
                and len(val) >= 6)
        if not hide:
            return m.group()
        return f"{word}{m.group('sep')}{_HIDDEN}"

    return _KEYWORD.sub(kw, text)


def fmt_time(t: float) -> str:
    t = max(0, int(t))
    return f"{t // 60}:{t % 60:02d}"


# ---------------------------------------------------------------- всё внешнее

class Host:
    """Команды, запись, whisper, видеокарта, /proc. В тестах подменяется заглушкой."""

    def __init__(self, cfg: dict):
        self.cfg = cfg

    def run(self, cmd: list[str], timeout: float = 10) -> tuple[int, str]:
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                               stdin=subprocess.DEVNULL)
        except (OSError, subprocess.TimeoutExpired):
            return 127, ""
        return p.returncode, p.stdout

    def screen_recording(self) -> bool:
        return screen_recording()

    def free_vram_mib(self) -> int | None:
        rc, out = self.run(["nvidia-smi", "--query-gpu=memory.free",
                            "--format=csv,noheader,nounits"], timeout=10)
        try:
            vals = [int(x.strip()) for x in out.split() if x.strip()]
        except ValueError:
            return None
        return max(vals) if rc == 0 and vals else None

    def models(self) -> dict[str, str]:
        return find_models(Path(self.cfg["hf_hub"]).expanduser())

    def record(self, source: str, seconds: int) -> bytes:
        """Сырые PCM s16le 16 кГц моно ровно на seconds секунд (parec)."""
        need = seconds * RATE * 2
        cmd = ["parec", f"--device={source}", "--rate=16000", "--channels=1",
               "--format=s16le", "--raw", "--latency-msec=200",
               "--client-name=heather-ears", "--stream-name=heather-ears"]
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                    stdin=subprocess.DEVNULL, start_new_session=True)
        except OSError as e:
            raise EarsError(f"не запустился parec: {e}") from e
        buf = bytearray()
        deadline = time.monotonic() + seconds + 8
        try:
            assert proc.stdout
            fd = proc.stdout.fileno()
            while len(buf) < need:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                ready, _, _ = select.select([fd], [], [], min(left, 1.0))
                if not ready:
                    continue
                chunk = os.read(fd, min(65536, need - len(buf)))
                if not chunk:
                    break
                buf += chunk
        finally:
            _stop(proc)
        if len(buf) < RATE * 2:
            raise EarsError("запись не получилась: источник звука не отдал данных")
        return bytes(buf)

    def transcribe(self, wav: Path, choice: ModelChoice, language: str, vad: float,
                   timeout: float) -> dict:
        py = Path(str(self.cfg["whisper_python"])).expanduser()
        if not py.exists():
            raise EarsError(f"нет python окружения whisperx: {py}")
        cmd = ["nice", "-n", "19", str(py), "-I", str(HERE / "whisper_worker.py"),
               "--audio", str(wav), "--model", choice.path, "--model-name", choice.name,
               "--device", choice.device, "--compute", choice.compute,
               "--language", language or "auto", "--vad-threshold", str(vad),
               "--cpu-model", choice.cpu_path, "--cpu-model-name", choice.cpu_name,
               "--threads", str(CPU_THREADS)]
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    stdin=subprocess.DEVNULL, env=whisper_env(py),
                                    cwd=str(wav.parent), start_new_session=True)
        except OSError as e:
            raise EarsError(f"whisper не запустился: {e}") from e
        try:
            out, _ = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            _stop(proc)
            raise EarsError(f"whisper не уложился в {int(timeout)} с — остановила")
        lines = [ln for ln in out.decode("utf-8", "replace").splitlines() if ln.startswith("{")]
        try:
            res = json.loads(lines[-1])
        except (IndexError, ValueError):
            raise EarsError(f"whisper завершился без ответа (код {proc.returncode})") from None
        if not res.get("ok"):
            raise EarsError(f"whisper: {str(res.get('error', 'ошибка'))[:200]}")
        return res


def _stop(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        for sig, wait in ((signal.SIGTERM, 3), (signal.SIGKILL, 3)):
            try:
                os.killpg(proc.pid, sig)
            except (ProcessLookupError, PermissionError):
                break
            try:
                proc.wait(wait)
                break
            except subprocess.TimeoutExpired:
                continue
    try:
        proc.wait(1)
    except subprocess.TimeoutExpired:
        pass
    for f in (proc.stdout, proc.stderr):
        if f:
            f.close()


def whisper_env(py: Path) -> dict:
    """Окружение для whisper: без сети (офлайн-флаги и мёртвый прокси), без секретов,
    с библиотеками CUDA из venv (nvidia-*-cu12)."""
    env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "LC_ALL", "USER",
                                       "XDG_RUNTIME_DIR", "CUDA_VISIBLE_DEVICES")
           if k in os.environ}
    dead = "http://127.0.0.1:9"
    env.update({"HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1", "HF_DATASETS_OFFLINE": "1",
                "HF_HUB_DISABLE_TELEMETRY": "1", "DO_NOT_TRACK": "1",
                "HTTP_PROXY": dead, "HTTPS_PROXY": dead, "ALL_PROXY": dead,
                "http_proxy": dead, "https_proxy": dead, "all_proxy": dead, "NO_PROXY": "",
                "OMP_NUM_THREADS": str(CPU_THREADS), "PYTHONDONTWRITEBYTECODE": "1"})
    venv = py.parent.parent
    libs = sorted(str(p) for p in venv.glob("lib/python3*/site-packages/nvidia/*/lib") if p.is_dir())
    if libs:
        env["LD_LIBRARY_PATH"] = ":".join(libs)
    return env


# ---------------------------------------------------------------- журнал

class Journal:
    """state/journal.json — счётчики, время последнего прослушивания и короткий список
    обращений (время, инструмент, секунды, исход); state/mic.log — каждое открытие микрофона
    строкой для хозяина. Ни слов, ни звука здесь нет."""

    def __init__(self, state_dir: Path):
        self.dir = Path(state_dir)
        self.file = self.dir / "journal.json"
        self.mic_log = self.dir / "mic.log"
        self.last_file = self.dir / "last_listen"     # пишется только под блокировкой прослушивания

    @contextlib.contextmanager
    def _write_lock(self):
        self.dir.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.dir / "journal.lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def _atomic(self, path: Path, text: str) -> None:
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(3)}.tmp")
        tmp.write_text(text, "utf-8")
        tmp.replace(path)

    def load(self) -> dict:
        try:
            d = json.loads(self.file.read_text("utf-8"))
            if isinstance(d, dict):
                d.setdefault("counters", {})
                d.setdefault("calls", [])
                return d
        except (OSError, ValueError):
            pass
        return {"counters": {}, "calls": []}

    def note(self, tool: str, outcome: str, seconds: int, now: float) -> None:
        with self._write_lock():
            d = self.load()
            c = d["counters"]
            c[tool] = c.get(tool, 0) + 1
            c[f"{tool}:{outcome}"] = c.get(f"{tool}:{outcome}", 0) + 1
            d["calls"] = (d["calls"] + [{"ts": round(now), "time": time.strftime(
                "%Y-%m-%d %H:%M:%S", time.localtime(now)), "tool": tool, "seconds": seconds,
                "outcome": outcome}])[-JOURNAL_KEEP:]
            self._atomic(self.file, json.dumps(d, ensure_ascii=False, indent=1))

    def last_listen(self) -> float:
        try:
            return float(self.last_file.read_text().strip())
        except (OSError, ValueError):
            return 0.0

    def mark_listen(self, now: float) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        self._atomic(self.last_file, f"{now:.3f}\n")

    def mic_opened(self, seconds: int, device: str, now: float) -> None:
        line = (f"{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(now))} — микрофон "
                f"{device} открыт на {seconds} с по вызову Хизер\n")
        with self._write_lock():
            try:
                old = self.mic_log.read_text("utf-8").splitlines(keepends=True)
            except OSError:
                old = []
            self._atomic(self.mic_log, "".join((old + [line])[-MIC_LOG_KEEP:]))


# ---------------------------------------------------------------- сами уши

def _seconds(value, default: int, maximum: int) -> tuple[int, str]:
    try:
        s = int(round(float(value)))
    except (TypeError, ValueError):
        return default, ""
    if s > maximum:
        return maximum, f"Больше {maximum} с нельзя — записала {maximum} с."
    return max(MIN_SECONDS, s), ""


LANG_ALIASES = {"русский": "ru", "russian": "ru", "английский": "en", "english": "en",
                "авто": "auto", "auto": "auto", "": "auto"}


def _language(value) -> str:
    v = str(value or "").strip().lower()
    v = LANG_ALIASES.get(v, v)
    return v if v == "auto" or re.fullmatch(r"[a-z]{2,3}", v) else "auto"


class Ears:
    def __init__(self, base: Path = HERE, host: Host | None = None, clock=time.time,
                 owner_config: Path | None = None):
        self.base = Path(base)
        self.state_dir = self.base / "state"
        self.tmp = self.base / "tmp"
        self.owner_config = owner_config
        self.host = host
        self.clock = clock
        self.journal = Journal(self.state_dir)

    def config(self) -> dict:
        return load_config(self.base, self.owner_config)

    def _host(self, cfg: dict) -> Host:
        return self.host if self.host is not None else Host(cfg)

    # -------------------------------------------------- блокировка
    @contextlib.contextmanager
    def _lock(self):
        self.state_dir.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.state_dir / "listen.lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
                return
            try:
                yield True
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def cooldown_left(self, locked: bool = False) -> float:
        now = self.clock()
        last = self.journal.last_listen()
        if last > now:                 # часы ушли назад: считать от «сейчас», а не ждать сутки
            if locked:
                self.journal.mark_listen(now)
            return float(COOLDOWN)
        return max(0.0, COOLDOWN - (now - last))

    def _clean_tmp(self) -> None:
        """Остатки прошлых записей (если процесс падал). Только под блокировкой."""
        if not self.tmp.is_dir():
            return
        for p in self.tmp.iterdir():
            if p.is_file() and p.name.startswith("ears-"):
                with contextlib.suppress(OSError):
                    p.unlink()

    # -------------------------------------------------- источники
    def system_source(self, host: Host) -> tuple[str, str]:
        rc, default = host.run(["pactl", "get-default-sink"])
        _, sinks = host.run(["pactl", "-f", "json", "list", "sinks"])
        sink = pick_default_sink(default if rc == 0 else "", _json_list(sinks))
        if sink:
            return monitor_of(sink), f"{short_name(sink)}, монитор выхода"
        if rc == 0 and default.strip():
            return f"{default.strip()}.monitor", "монитор выхода по умолчанию"
        raise EarsError("не нашла выход звука PipeWire (pactl не ответил)")

    def mic_source(self, host: Host) -> tuple[str, str]:
        rc, default = host.run(["pactl", "get-default-source"])
        _, sources = host.run(["pactl", "-f", "json", "list", "sources"])
        src = pick_default_source(default if rc == 0 else "", _json_list(sources))
        if src:
            return str(src["name"]), short_name(src)
        if rc == 0 and default.strip() and not default.strip().endswith(".monitor"):
            return default.strip(), default.strip()[-40:]
        raise EarsError("не нашла микрофон в PipeWire")

    # -------------------------------------------------- слушать
    def listen_system(self, seconds=None, language=None) -> tuple[bool, str]:
        return self._listen("listen_system", seconds, language)

    def listen_mic(self, seconds=None, language=None) -> tuple[bool, str]:
        return self._listen("listen_mic", seconds, language)

    def _listen(self, tool: str, seconds, language) -> tuple[bool, str]:
        mic = tool == "listen_mic"
        secs, clamp_note = _seconds(seconds, *((MIC_DEFAULT, MIC_MAX) if mic
                                                else (SYSTEM_DEFAULT, SYSTEM_MAX)))
        lang = _language(language)
        cfg = self.config()
        now = self.clock()
        if mic and not cfg["mic_enabled"]:
            self.journal.note(tool, "refused_mic_disabled", 0, now)
            extra = f" ({cfg['config_error']})" if cfg.get("config_error") else ""
            return False, ("Микрофон выключен хозяином (mic_enabled=false)" + extra +
                           ". Включить его может только он сам.")
        host = self._host(cfg)
        if host.screen_recording():
            self.journal.note(tool, "refused_screen_recording", 0, now)
            return False, "Идёт запись экрана — сейчас я ничего не слушаю. Попробуй после записи."
        with self._lock() as got:
            if not got:
                self.journal.note(tool, "refused_busy", 0, now)
                return False, "Я уже слушаю или распознаю другую запись — подожди, пока закончу."
            left = self.cooldown_left(locked=True)
            if left > 0:
                self.journal.note(tool, "refused_cooldown", 0, now)
                return False, (f"Слушать можно не чаще раза в 5 минут (система и микрофон вместе). "
                               f"Следующий раз — через {max(1, math.ceil(left / 60))} мин. "
                               "Что играет, можно узнать без записи — now_playing.")
            self._clean_tmp()
            try:
                return self._listen_locked(tool, mic, secs, clamp_note, lang, cfg, host)
            except EarsError as e:
                self.journal.note(tool, "error", secs, self.clock())
                return False, f"Не получилось: {e}"
            finally:
                self._clean_tmp()

    def _listen_locked(self, tool, mic, secs, clamp_note, lang, cfg, host) -> tuple[bool, str]:
        source, label = (self.mic_source if mic else self.system_source)(host)
        start = self.clock()
        if mic:                                   # хозяин должен видеть, когда его слушали
            self.journal.mic_opened(secs, label, start)
        self.journal.mark_listen(start)           # лимит считается с начала записи
        pcm = host.record(source, secs)
        what = "Микрофон" if mic else "Звук системы"
        head = f"{what}, {len(pcm) // (RATE * 2)} с ({label})."
        if clamp_note:
            head += " " + clamp_note
        if host.screen_recording():               # запись экрана началась, пока слушала
            self.journal.note(tool, "dropped_screen_recording", secs, self.clock())
            return False, "Пока я слушала, началась запись экрана — запись выбросила, не распознаю."

        lv = levels(pcm)
        loud = f"около {lv.p95:.0f} дБ"
        if lv.p95 < SILENCE_DB:
            self.journal.note(tool, "silence", secs, self.clock())
            msg = ("Речи нет: тишина, микрофон почти ничего не слышит." if mic else
                   "Тишина: на компьютере сейчас ничего не звучит.")
            return True, f"{head}\n{msg} (громкость {loud}; whisper не запускала.)"
        if mic and lv.spread < NOISE_SPREAD_DB:
            self.journal.note(tool, "noise", secs, self.clock())
            return True, (f"{head}\nРечи нет, фоновый шум: ровный звук {loud} (вентиляторы, "
                          "гул). Слов не распознавала.")

        models = host.models()
        choice = choose_model(host.free_vram_mib(), models)
        if choice is None:
            raise EarsError("не нашла скачанных моделей faster-whisper в " + str(cfg["hf_hub"]))
        self.tmp.mkdir(parents=True, exist_ok=True)
        wav = self.tmp / f"ears-{secrets.token_hex(6)}.wav"
        try:
            fd = os.open(wav, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as f, wave.open(f, "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(RATE)
                w.writeframes(pcm)
            del pcm
            if host.screen_recording():
                self.journal.note(tool, "dropped_screen_recording", secs, self.clock())
                return False, "Началась запись экрана — распознавать не стала, запись удалила."
            timeout = 180 + secs * (12 if choice.device == "cpu" else 4)
            res = host.transcribe(wav, choice, lang, VAD_MIC if mic else VAD_SYSTEM, timeout)
        finally:
            with contextlib.suppress(OSError):
                wav.unlink()

        segs = clean_segments(res.get("segments") or [], strict=mic)
        model_line = (f"Модель {res.get('model') or choice.name}, "
                      f"{'видеокарта' if res.get('device', choice.device) == 'cuda' else 'процессор'}.")
        notes = [n for n in (choice.note, res.get("fallback", "")) if n]
        if float(res.get("speech_seconds", 1) or 0) < 0.3:
            notes = []                           # VAD речи не нашёл — модель не загружалась
        tail = "Запись удалена, текст нигде не сохранён."
        if not segs:
            outcome = "noise" if mic else "no_words"
            self.journal.note(tool, outcome, secs, self.clock())
            msg = ("Речи нет, фоновый шум (whisper слов не нашёл)." if mic else
                   f"Звук есть ({loud}), но слов не разобрать: похоже на музыку без слов или шум.")
            return True, "\n".join([head, msg, *notes, tail])
        lang_line = ""
        if res.get("language"):
            lang_line = f" Язык: {res['language']}"
            if lang == "auto":
                lang_line += f" (определён сам, уверенность {float(res.get('language_probability') or 0):.0%})"
            lang_line += "."
        lines = [f"[{fmt_time(s['start'])}–{fmt_time(s['end'])}] {mask_secrets(s['text'])}"
                 for s in segs]
        body = "\n".join(lines)
        if len(body) > 8000:
            body = body[:8000] + "\n…(дальше обрезано)"
        self.journal.note(tool, "speech", secs, self.clock())
        return True, "\n".join([head + " " + model_line + lang_line, *notes, body, tail])

    # -------------------------------------------------- без записи
    def now_playing(self) -> tuple[bool, str]:
        cfg = self.config()
        host = self._host(cfg)
        rc, default = host.run(["pactl", "get-default-sink"])
        _, sinks_raw = host.run(["pactl", "-f", "json", "list", "sinks"])
        sinks = _json_list(sinks_raw)
        sink = pick_default_sink(default if rc == 0 else "", sinks)
        _, inputs_raw = host.run(["pactl", "-f", "json", "list", "sink-inputs"])
        _, outputs_raw = host.run(["pactl", "-f", "json", "list", "source-outputs"])
        _, players_raw = host.run(["playerctl", "-a", "metadata", "--format",
                                   "{{playerName}}\t{{status}}\t{{artist}}\t{{title}}"])
        return True, describe_playing(sink, sinks, _json_list(inputs_raw),
                                      _json_list(outputs_raw), players_raw)

    def status(self) -> tuple[bool, str]:
        cfg = self.config()
        d = self.journal.load()
        c = d.get("counters", {})
        left = self.cooldown_left()
        mic = "включён" if cfg["mic_enabled"] else "выключен хозяином"
        lines = [f"Микрофон: {mic} (менять может только хозяин).",
                 ("Слушать можно сейчас." if left <= 0 else
                  f"Следующее прослушивание — через {max(1, math.ceil(left / 60))} мин."),
                 f"Всего: звук системы — {c.get('listen_system', 0)}, "
                 f"микрофон — {c.get('listen_mic', 0)} (с отказами)."]
        if cfg.get("config_error"):
            lines.append(cfg["config_error"])
        mics = [x for x in d.get("calls", []) if x.get("tool") == "listen_mic"
                and not str(x.get("outcome", "")).startswith("refused")][-5:]
        if mics:
            lines.append("Последние открытия микрофона: " +
                         ", ".join(f"{x['time']} ({x['seconds']} с)" for x in mics) + ".")
        return True, "\n".join(lines)


def _prop(o: dict, key: str) -> str:
    return str((o.get("properties") or {}).get(key) or "")


def describe_playing(sink: dict | None, sinks: list, inputs: list, outputs: list,
                     players_raw: str) -> str:
    lines = []
    if sink:
        vol = ""
        try:
            v = next(iter((sink.get("volume") or {}).values()))
            vol = f", громкость {v.get('value_percent')}"
        except (StopIteration, AttributeError):
            pass
        state = str(sink.get("state", "")).upper()
        state_ru = {"RUNNING": "звучит", "IDLE": "тихо", "SUSPENDED": "спит"}.get(state, state.lower())
        lines.append(f"Выход по умолчанию: {short_name(sink)} — {state_ru}{vol}"
                     f"{', выключен звук' if sink.get('mute') else ''}.")
    else:
        lines.append("Выход звука по умолчанию не нашла (pactl не ответил).")

    by_index = {s.get("index"): s for s in sinks if isinstance(s, dict)}
    streams = []
    for i in inputs:
        if not isinstance(i, dict):
            continue
        app = _prop(i, "application.name") or _prop(i, "application.process.binary") or "?"
        binary = _prop(i, "application.process.binary")
        media = _prop(i, "media.name")
        where = by_index.get(i.get("sink"))
        state = "на паузе" if i.get("corked") else "играет"
        if i.get("mute"):
            state += ", без звука"
        bits = [app + (f" ({binary})" if binary and binary.lower() not in app.lower() else "")]
        if media and media.lower() not in ("playback", "audio stream", "audiostream", app.lower()):
            bits.append(f"«{media[:80]}»")
        if where and sink and where.get("name") != sink.get("name"):
            bits.append(f"→ {short_name(where)}")
        streams.append(f"  • {' '.join(bits)} — {state}")
    lines.append("Звучат приложения:" if streams else "Приложения сейчас ничего не воспроизводят.")
    lines += streams

    players = []
    for ln in (players_raw or "").splitlines():
        parts = ln.split("\t")
        if len(parts) < 4 or not parts[0].strip():
            continue
        name, status, artist, title = (p.strip() for p in parts[:4])
        st = {"Playing": "играет", "Paused": "пауза", "Stopped": "остановлен"}.get(status, status)
        what = " — ".join(x for x in (artist, title) if x) or "без названия"
        players.append(f"  • {name}: {st} — {what[:160]}")
    if players:
        lines.append("Плееры (MPRIS):")
        lines += players

    users = sorted({_prop(o, "application.name") or _prop(o, "application.process.binary") or "?"
                    for o in outputs if isinstance(o, dict)
                    and _prop(o, "application.name") != "heather-ears"
                    and not str(_prop(o, "media.class")).startswith("Stream/Input/Video")})
    if users:
        lines.append("Микрофон сейчас занят: " + ", ".join(users) +
                     " (возможно, звонок или запись).")
    return mask_secrets("\n".join(lines))
