"""Голосовой разговор, сторона демона: запускает и гасит уши (listen_worker.py).

Процесс ушей запускается Python'ом из whisperx-pipe (там faster-whisper, onnxruntime, CUDA) в
своей группе процессов; stop() гасит всю группу — и parec, и модель, видеопамять свободна.
До запуска проверяется то, что можно проверить быстро: есть ли микрофон (и это не монитор
выхода), свободна ли видеокарта, скачана ли модель. Пока уши работают, раз в 1,5 с
смотрится, не взял ли микрофон кто-то ещё (звонок) — тогда событие mic_busy.

Окружение процесса ушей — без секретов демона и без сети: офлайн-флаги Hugging Face и
мёртвый прокси (как у модуля ears).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import subprocess
from collections import deque
from pathlib import Path
from typing import Callable

from . import config
from . import listen_logic as L

log = logging.getLogger("heather.listen")

WORKER = Path(__file__).with_name("listen_worker.py")
START_TIMEOUT = 120          # загрузка модели с диска в видеопамять
MIC_POLL_SEC = 1.5

# коды ошибок → строка хозяину
ERROR_TEXT = {
    "mic": "микрофона нет или он не открылся",
    "gpu": "видеокарта занята",
    "model": "модель распознавания не загрузилась",
    "crash": "процесс распознавания упал",
    "python": "не нашла Python с faster-whisper",
    "timeout": "распознавание не запустилось за две минуты",
}


class ListenError(Exception):
    def __init__(self, code: str, detail: str = ""):
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail

    def human(self) -> str:
        base = ERROR_TEXT.get(self.code, self.code)
        return f"{base} ({self.detail})" if self.detail and self.code in ("gpu", "mic") else base


def _run(cmd: list[str], timeout: float = 5) -> tuple[int, str]:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout
    except (OSError, subprocess.SubprocessError):
        return -1, ""


def find_model(cfg: dict) -> str | None:
    """Путь к локальной модели: сам путь, если это папка с model.bin, иначе снимок
    models--*--faster-whisper-<имя> в кэше Hugging Face."""
    name = str(cfg["model"])
    p = Path(name).expanduser()
    if p.is_dir() and (p / "model.bin").exists():
        return str(p)
    hub = Path(str(cfg["hf_hub"])).expanduser()
    for repo in sorted(hub.glob(f"models--*--faster-whisper-{name}")):
        for snap in sorted((repo / "snapshots").glob("*"), key=lambda s: s.stat().st_mtime,
                           reverse=True):
            if (snap / "model.bin").exists():
                return str(snap)
    return None


def default_mic() -> tuple[str, int | None]:
    """(имя, индекс) микрофона по умолчанию; мониторы выходов микрофоном не считаются."""
    rc, name = _run(["pactl", "get-default-source"])
    name = name.strip()
    if rc != 0 or not name:
        raise ListenError("mic", "PipeWire не назвал микрофон по умолчанию")
    if name.endswith(".monitor"):
        raise ListenError("mic", "по умолчанию выбран монитор выхода, а не микрофон")
    _rc, raw = _run(["pactl", "-f", "json", "list", "sources"])
    try:
        sources = json.loads(raw or "[]")
    except ValueError:
        sources = []
    for s in sources:
        if s.get("name") == name:
            return name, s.get("index")
    raise ListenError("mic", f"нет источника {name}")


def free_vram_mib() -> int | None:
    rc, out = _run(["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"])
    if rc != 0:
        return None
    try:
        return int(out.strip().splitlines()[0])
    except (ValueError, IndexError):
        return None


def worker_env(py: Path) -> dict:
    """Без секретов, без сети, с библиотеками CUDA из venv (nvidia-*-cu12)."""
    env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "LC_ALL", "USER",
                                       "XDG_RUNTIME_DIR", "CUDA_VISIBLE_DEVICES",
                                       "PULSE_SERVER", "PIPEWIRE_REMOTE")
           if k in os.environ}
    dead = "http://127.0.0.1:9"
    env.update({"HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1", "HF_DATASETS_OFFLINE": "1",
                "HF_HUB_DISABLE_TELEMETRY": "1", "DO_NOT_TRACK": "1",
                "HTTP_PROXY": dead, "HTTPS_PROXY": dead, "ALL_PROXY": dead,
                "http_proxy": dead, "https_proxy": dead, "all_proxy": dead, "NO_PROXY": "",
                "OMP_NUM_THREADS": "4", "PYTHONDONTWRITEBYTECODE": "1",
                "PYTHONUNBUFFERED": "1"})
    venv = py.parent.parent
    libs = sorted(str(p) for p in venv.glob("lib/python3*/site-packages/nvidia/*/lib")
                  if p.is_dir())
    if libs:
        env["LD_LIBRARY_PATH"] = ":".join(libs)
    return env


def foreign_mic_users(outputs: list, source_index: int | None, our_pid: int | None,
                      ignore: list[str]) -> list[str]:
    """Кто, кроме нас, пишет с нашего микрофона (звонок, запись)."""
    users = []
    for o in outputs or []:
        if not isinstance(o, dict):
            continue
        if source_index is not None and o.get("source") != source_index:
            continue
        props = o.get("properties") or {}
        pid = str(props.get("application.process.id", ""))
        if our_pid and pid == str(our_pid):
            continue
        names = [str(props.get(k, "")) for k in ("application.name", "media.name",
                                                  "application.process.binary",
                                                  "application.id")]
        if any(ig and any(ig.lower() in n.lower() for n in names) for ig in ignore):
            continue
        users.append(next((n for n in names if n), "неизвестное приложение"))
    return users


class Listener:
    """Один процесс ушей. on_event(событие) вызывается в цикле ядра."""

    def __init__(self, on_event: Callable[[dict], None], cfg_path: Path | None = None,
                 words_path: Path | None = None, screenrec_pid: Path | None = None,
                 extra_args: list[str] | None = None, source: str = "mic"):
        """extra_args — только для проверок (например, --file вместо микрофона).
        source="phone" — звук не с микрофона компьютера, а с телефона: ядро подаёт его через
        feed(); микрофон PipeWire не открывается и не проверяется."""
        self.on_event = on_event
        self.source = source
        self.profile = "phone" if source == "phone" else None
        self._wfd: int | None = None
        self._pend = b""
        self.extra_args = list(extra_args or [])
        self.cfg_path = cfg_path if cfg_path is not None else config.LISTEN_CONFIG
        self.words_paths = ([words_path] if words_path is not None
                            else [config.VOICE_WORDS_BASE, config.VOICE_WORDS])
        self.screenrec_pid = screenrec_pid if screenrec_pid is not None else config.SCREENREC_PID
        self.cfg = L.load_config(self.cfg_path, self.profile)
        self.proc: asyncio.subprocess.Process | None = None
        self.tasks: list[asyncio.Task] = []
        self.stopping = False
        self.mic_open = False
        self.muted = False
        self.speaking = False         # хозяин говорит (или его реплика ещё распознаётся)
        self.held = False
        self.parec_pid: int | None = None
        self.source_index: int | None = None
        self.final_sent = False       # уже сказали ядру, почему уши кончились
        self.stderr_tail: deque[str] = deque(maxlen=20)
        self._started: asyncio.Future | None = None
        self._reader: asyncio.Task | None = None
        self.idle_event = asyncio.Event()
        self.idle_event.set()

    @property
    def running(self) -> bool:
        return self.proc is not None and self.proc.returncode is None and not self.stopping

    # ------------------------------------------------------------------ запуск
    async def start(self) -> None:
        """Запустить уши и дождаться, что микрофон открыт. ListenError — если нельзя.
        stop(), пришедший посреди проверок, обрывает запуск: микрофон не откроется."""
        self.stopping = False
        self.final_sent = False
        cfg = self.cfg = L.load_config(self.cfg_path, self.profile)
        if cfg.get("_error"):
            log.warning("config/listen.json испорчен (%s) — беру значения по умолчанию",
                        cfg["_error"])
        py = Path(str(cfg["whisper_python"])).expanduser()
        if not py.exists():
            raise ListenError("python", str(py))
        model = find_model(cfg)
        if not model:
            raise ListenError("model", f"не скачана модель {cfg['model']}")
        phone = self.source == "phone"
        if phone:
            mic, self.source_index = "телефон", None
        else:
            mic, self.source_index = await asyncio.to_thread(default_mic)
        self._check_stopping()
        if cfg["device"] == "cuda":
            free = await asyncio.to_thread(free_vram_mib)
            self._check_stopping()
            if free is None:
                raise ListenError("gpu", "nvidia-smi не отвечает")
            if free < int(cfg["min_free_vram_mib"]):
                raise ListenError("gpu", f"свободно {free} МиБ, нужно {cfg['min_free_vram_mib']}")
        args = [str(py), "-I", str(WORKER), "--model", model, "--model-name", str(cfg["model"]),
                "--device", str(cfg["device"]), "--compute", str(cfg["compute_type"]),
                "--source", "" if phone else mic, "--config", str(self.cfg_path),
                "--screenrec-pid", str(self.screenrec_pid)]
        for w in self.words_paths:
            args += ["--words", str(w)]
        rfd = None
        if phone:
            rfd, wfd = os.pipe()
            try:
                import fcntl
                fcntl.fcntl(wfd, 1031, 1 << 20)       # F_SETPIPE_SZ: ~30 с звука в запасе
            except OSError:
                pass
            os.set_blocking(wfd, False)
            self._wfd = wfd
            args += ["--stream-fd", str(rfd), "--profile", "phone"]
        args += self.extra_args
        self._check_stopping()
        loop = asyncio.get_running_loop()
        self._started = loop.create_future()
        try:
            self.proc = await asyncio.create_subprocess_exec(
                *args, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, env=worker_env(py), start_new_session=True,
                pass_fds=(rfd,) if rfd is not None else ())
        finally:
            if rfd is not None:
                os.close(rfd)                     # у нас остаётся только конец для записи
        if self.stopping:                      # остановили, пока процесс запускался
            self.kill_now()
            await self.stop()
            raise ListenError("crash", "остановлено")
        log.info("уши: запускаю (%s, %s %s, микрофон %s)", cfg["model"], cfg["device"],
                 cfg["compute_type"], mic)
        self._reader = loop.create_task(self._read_out())
        self.tasks = [self._reader, loop.create_task(self._read_err()),
                      loop.create_task(self._watch_exit())]
        try:
            await asyncio.wait_for(asyncio.shield(self._started), START_TIMEOUT)
        except asyncio.TimeoutError:
            await self.stop()
            raise ListenError("timeout") from None
        except ListenError:
            await self.stop()
            raise
        if not phone:
            self.tasks.append(loop.create_task(self._poll_mic()))

    def _check_stopping(self) -> None:
        if self.stopping:
            raise ListenError("crash", "остановлено")

    # ------------------------------------------------------------------ команды
    def _send(self, obj: dict) -> None:
        p = self.proc
        if p is None or p.returncode is not None or p.stdin is None or p.stdin.is_closing():
            return
        try:
            p.stdin.write((json.dumps(obj) + "\n").encode())
        except (ConnectionError, RuntimeError):
            pass

    def feed(self, pcm: bytes) -> bool:
        """Звук с телефона (PCM s16le 16 кГц моно). Не ждёт: если уши не успевают — кусок
        выброшен (False). Нигде не сохраняется: из памяти сразу в канал процесса ушей.
        Недописанный хвост (канал заполнился посреди куска) дописывается следующим разом:
        иначе поток съехал бы на полотсчёта и дальше был бы шумом."""
        w = self._wfd
        if w is None or not self.running:
            return False
        pcm = pcm[: len(pcm) - len(pcm) % 2]
        ok = True
        if self._pend and len(self._pend) > 1 << 20:
            ok = False                           # уши стоят — новый звук не копим
            data = self._pend
        else:
            data = self._pend + pcm
        if not data:
            return False
        try:
            n = os.write(w, data)
        except BlockingIOError:
            n = 0
        except OSError:
            return False
        self._pend = data[n:]
        return ok and n == len(data)

    def _close_feed(self) -> None:
        self._pend = b""
        w, self._wfd = self._wfd, None
        if w is not None:
            try:
                os.close(w)
            except OSError:
                pass

    def mute(self) -> None:
        self.muted = True
        self._send({"op": "mute"})

    def unmute(self, tail_ms: int | None = None) -> None:
        self.muted = False
        self._send({"op": "unmute", "tail_ms": int(self.cfg["echo_tail_ms"] if tail_ms is None
                                                   else tail_ms)})

    def hold(self, on: bool | None = None) -> None:
        self._send({"op": "hold", "on": on})

    def send_now(self) -> None:
        self._send({"op": "send_now"})

    # ------------------------------------------------------------------ остановка
    def kill_now(self) -> None:
        """Сразу, без ожидания (сон компьютера, запись экрана, блокировка): вся группа —
        SIGKILL, микрофон закрыт. Уборку доделает stop()."""
        p = self.proc
        if p is not None and p.returncode is None:
            self.stopping = True
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        self._set_mic(False)

    async def stop(self) -> None:
        """Погасить уши: мягко, через 3 с — всю группу процессов SIGKILL."""
        self.stopping = True
        p = self.proc
        if p is not None and p.returncode is None:
            self._send({"op": "stop"})
            try:
                if p.stdin and not p.stdin.is_closing():
                    p.stdin.close()
            except (ConnectionError, RuntimeError):
                pass
            try:
                await asyncio.wait_for(p.wait(), 3)
            except asyncio.TimeoutError:
                pass
        if p is not None:
            try:
                os.killpg(p.pid, signal.SIGKILL)     # и parec, если вдруг остался
            except (ProcessLookupError, PermissionError):
                pass
            if p.returncode is None:
                try:
                    await asyncio.wait_for(p.wait(), 3)
                except asyncio.TimeoutError:
                    log.error("уши: процесс %d не завершился", p.pid)
        self._close_feed()
        for t in self.tasks:
            if t is not asyncio.current_task():
                t.cancel()
        self.tasks = []
        self._set_mic(False)
        self.speaking = False
        self.held = False
        self.muted = False
        self.idle_event.set()
        if self._started is not None and not self._started.done():
            self._started.set_exception(ListenError("crash", "остановлено"))
            self._started.exception()       # прочитано — без «Future exception was never retrieved»

    # ------------------------------------------------------------------ события процесса
    def _set_mic(self, on: bool) -> None:
        if self.mic_open != on:
            self.mic_open = on
            self.on_event({"type": "mic", "open": on})

    async def _read_out(self) -> None:
        assert self.proc and self.proc.stdout
        try:
            while True:
                line = await self.proc.stdout.readline()
                if not line:
                    return
                try:
                    ev = json.loads(line)
                except ValueError:
                    log.warning("уши: непонятная строка (%d байт)", len(line))
                    continue
                if isinstance(ev, dict):
                    self._event(ev)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 — без чтения событий уши слепы: гасить
            self._broken(f"чтение событий: {type(e).__name__}")

    def _event(self, ev: dict) -> None:
        t = ev.get("type")
        if t == "listening":
            self.parec_pid = ev.get("pid") or None
            self._set_mic(True)
            if self._started and not self._started.done():
                self._started.set_result(True)
        elif t == "speech_start":
            self.speaking = True
            self.idle_event.clear()
        elif t == "idle":
            self.speaking = False
            self.idle_event.set()
        elif t in ("held", "released", "hold_expired"):
            self.held = t == "held"
        elif t in ("error", "recording"):
            self.final_sent = True
            if self._started and not self._started.done():
                err = ListenError(ev.get("code", "crash") if t == "error" else "recording",
                                  str(ev.get("message", ""))[:240])
                self._started.set_exception(err)
                return                       # start() сам скажет ядру
        if t == "transcript":
            log.info("уши: распознано %d знаков%s (звук %.1f с, распознавание %.2f с)",
                     len(ev.get("text", "")), ", неуверенно" if ev.get("unsure") else "",
                     ev.get("audio_s", 0), ev.get("asr_s", 0))
        elif t == "dropped":
            log.info("уши: отброшено — %s", ev.get("reason", "?"))
        elif t in ("ready", "error", "recording", "stopped"):
            log.info("уши: %s %s", t, str(ev.get("message", ev.get("model", "")))[:200])
        self.on_event(ev)

    async def _read_err(self) -> None:
        """stderr читается кусками, а не строками: прогресс-бар с \r без \n не должен
        уронить чтение (тогда pipe заполнится и процесс ушей встанет)."""
        assert self.proc and self.proc.stderr
        try:
            while True:
                chunk = await self.proc.stderr.read(4096)
                if not chunk:
                    return
                for s in chunk.decode("utf-8", "replace").replace("\r", "\n").splitlines():
                    s = s.strip()
                    if s:
                        self.stderr_tail.append(s[:300])
                        log.debug("уши stderr: %s", s[:300])
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            self._broken(f"чтение stderr: {type(e).__name__}")

    def _broken(self, why: str) -> None:
        if self.stopping:
            return
        log.error("уши: %s — гашу", why)
        self.final_sent = True
        self.kill_now()
        if self._started and not self._started.done():
            self._started.set_exception(ListenError("crash", why))
        else:
            self.on_event({"type": "error", "code": "crash", "message": why})

    async def _watch_exit(self) -> None:
        assert self.proc
        rc = await self.proc.wait()
        # последняя строка (например, {"type":"error","code":"gpu"}) могла ещё не дочитаться:
        # причину решаем по ней, а не «процесс упал»
        try:
            await asyncio.wait_for(asyncio.shield(self._reader), 2)
        except (asyncio.TimeoutError, asyncio.CancelledError, Exception):  # noqa: BLE001
            pass
        self._set_mic(False)
        self.speaking = False
        self.idle_event.set()
        if self.stopping:
            return
        if self._started and not self._started.done():
            tail = " / ".join(list(self.stderr_tail)[-2:])
            self._started.set_exception(ListenError("crash", f"код {rc}: {tail}"[:240]))
            return
        if not self.final_sent:
            log.error("уши: процесс завершился сам (код %s): %s", rc,
                      " / ".join(list(self.stderr_tail)[-3:]))
            self.on_event({"type": "error", "code": "crash", "message": f"код {rc}"})

    async def _poll_mic(self) -> None:
        while self.running:
            await asyncio.sleep(MIC_POLL_SEC)
            if not self.running:
                return
            rc, raw = await asyncio.to_thread(_run, ["pactl", "-f", "json", "list",
                                                     "source-outputs"])
            if rc != 0:
                continue
            try:
                outs = json.loads(raw or "[]")
            except ValueError:
                continue
            users = foreign_mic_users(outs, self.source_index, self.parec_pid,
                                      list(self.cfg["mic_busy_ignore"]))
            if users and self.running:
                self.final_sent = True
                self.on_event({"type": "mic_busy", "app": users[0]})
                return
