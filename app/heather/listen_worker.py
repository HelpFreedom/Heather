"""Уши голосового разговора — отдельный постоянный процесс (Python 3.11 из whisperx-pipe).

Живёт, пока включён режим «голосовой разговор»: модель faster-whisper загружается один раз,
микрофон читается через parec кадрами по 32 мс, Silero VAD (тот же onnx, что внутри
faster-whisper) решает, где речь, listen_logic.Endpointer — где конец реплики.

Связь с демоном — строки JSON:
  stdin  (команды): {"op": "mute"} | {"op": "unmute", "tail_ms": 400} | {"op": "hold", "on": true|false|null}
                    | {"op": "send_now"} | {"op": "stop"}
  stdout (события): loading, ready, listening (+pid parec), speech_start, waiting_more, held,
                    released, hold_expired, muted, unmuted, transcript (text, unsure, …),
                    dropped (причина, без слов), idle, recording, error (code, message), stopped
Закрылся stdin (демон умер) — процесс выходит. Его самого и parec держит prctl
PDEATHSIG: умер родитель — умирают и они, микрофон не остаётся открытым.

Приватность: звук только в памяти, на диск ничего не пишется; в сеть — ничего (офлайн-флаги
и мёртвый прокси ставит демон, модель — локальный путь). В stdout и stderr нет звука, а
слова — только в событии transcript (их демон и показывает в чате).
"""

import argparse
import ctypes
import json
import os
import queue
import signal
import subprocess
import sys
import threading
import time
import wave

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import listen_logic as L  # noqa: E402

FRAME_BYTES = L.FRAME * 2
_out_lock = threading.Lock()


def emit(obj):
    with _out_lock:
        sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
        sys.stdout.flush()


def log(msg):
    sys.stderr.write(f"listen_worker: {msg}\n")
    sys.stderr.flush()


def _pdeathsig(sig=signal.SIGTERM):
    """Умер родитель — прислать нам sig (Linux, prctl PR_SET_PDEATHSIG)."""
    try:
        ctypes.CDLL("libc.so.6", use_errno=True).prctl(1, int(sig), 0, 0, 0)
    except OSError:
        pass


def _child_preexec():
    _pdeathsig(signal.SIGKILL)


# ------------------------------------------------------------------------------- источники
class MicSource:
    """parec → кадры по 512 отсчётов. Читает поток отдельный, чтобы распознавание не
    задерживало чтение (иначе PipeWire выбросит звук)."""

    def __init__(self, device):
        self.device = device
        self.q = queue.Queue(maxsize=4000)          # ~2 минуты кадров
        self.proc = None

    def start(self):
        cmd = ["parec", "--rate=16000", "--channels=1", "--format=s16le", "--raw",
               "--latency-msec=30", "--client-name=heather-listen",
               "--stream-name=Хизер слушает"]
        if self.device:
            cmd.insert(1, f"--device={self.device}")
        self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     stdin=subprocess.DEVNULL, preexec_fn=_child_preexec)
        threading.Thread(target=self._read, name="mic", daemon=True).start()
        return self.proc.pid

    def _read(self):
        out = self.proc.stdout
        while True:
            buf = out.read(FRAME_BYTES)
            if not buf or len(buf) < FRAME_BYTES:
                self.q.put(None)
                return
            try:
                self.q.put_nowait(buf)
            except queue.Full:                      # главный поток застрял — старое выбросить
                try:
                    self.q.get_nowait()
                except queue.Empty:
                    pass
                self.q.put_nowait(buf)

    def error_text(self):
        try:
            return (self.proc.stderr.read(400) or b"").decode("utf-8", "replace").strip()
        except Exception:  # noqa: BLE001
            return ""

    def get(self, timeout):
        return self.q.get(timeout=timeout)

    def ready(self):
        """Кадры, которые уже пришли (пока шло распознавание)."""
        out = []
        while True:
            try:
                f = self.q.get_nowait()
            except queue.Empty:
                return out
            if f is None:                       # parec кончился — вернуть метку на место
                self.q.put(None)
                return out
            out.append(f)

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.kill()
            try:
                self.proc.wait(2)
            except subprocess.TimeoutExpired:
                pass


class FileSource:
    """Для проверок: WAV 16 кГц моно 16 бит как будто с микрофона. speed=0 — без пауз."""

    def __init__(self, path, speed, tail_s=4.0):
        with wave.open(path, "rb") as w:
            if w.getframerate() != L.RATE or w.getnchannels() != 1 or w.getsampwidth() != 2:
                raise ValueError("нужен WAV 16 кГц, моно, 16 бит")
            data = w.readframes(w.getnframes())
        data += b"\0" * int(tail_s * L.RATE) * 2      # тишина в конце — дать реплике кончиться
        self.frames = [data[i:i + FRAME_BYTES] for i in range(0, len(data) - FRAME_BYTES + 1,
                                                                FRAME_BYTES)]
        self.speed = speed
        self.i = 0
        self.t0 = None
        self.proc = None

    def start(self):
        self.t0 = time.monotonic()
        return 0

    def get(self, timeout):
        if self.i >= len(self.frames):
            return None
        if self.speed > 0:
            due = self.t0 + self.i * L.FRAME_S / self.speed
            wait = due - time.monotonic()
            if wait > 0:
                time.sleep(min(wait, timeout))
                if time.monotonic() < due:
                    raise queue.Empty
        f = self.frames[self.i]
        self.i += 1
        return f

    def ready(self):
        if self.speed <= 0:                     # «без пауз»: настоящего времени нет
            return []
        out = []
        now = time.monotonic()
        while self.i < len(self.frames) and self.t0 + self.i * L.FRAME_S / self.speed <= now:
            out.append(self.frames[self.i])
            self.i += 1
        return out

    def error_text(self):
        return ""

    def stop(self):
        pass


class StreamSource:
    """Звук с телефона: демон пишет PCM 16 кГц в канал (fd). Телефон шлёт звук только пока
    слышит голос (и 3 с после — этого хватает, чтобы конец реплики нашёлся по настоящему
    звуку). Пока телефон молчит, здесь идёт тишина в настоящем времени: VAD, «подожди» и
    пауза должны жить и без звука. Пришедший звук всегда идёт раньше тишины; тишина — только
    когда канал молчит дольше LAG_S (больше рывков мобильной сети: тишина посреди слова
    разорвала бы реплику)."""

    LAG_S = 1.0

    def __init__(self, fd):
        self.fd = fd
        self.q = queue.Queue(maxsize=4000)
        self.proc = None
        self.t0 = None
        self.n = 0                           # выдано кадров (звук + тишина)
        self.closed = False
        self.silence = bytes(FRAME_BYTES)

    def start(self):
        self.t0 = time.monotonic()
        threading.Thread(target=self._read, name="stream", daemon=True).start()
        return 0

    def _read(self):
        f = os.fdopen(self.fd, "rb", buffering=0)
        buf = b""
        while True:
            try:
                chunk = f.read(16384)
            except OSError:
                chunk = b""
            if not chunk:
                self.closed = True
                self.q.put(None)
                return
            buf += chunk
            while len(buf) >= FRAME_BYTES:
                fr, buf = buf[:FRAME_BYTES], buf[FRAME_BYTES:]
                try:
                    self.q.put_nowait(fr)
                except queue.Full:
                    try:
                        self.q.get_nowait()
                    except queue.Empty:
                        pass
                    self.q.put_nowait(fr)

    def _due(self):
        return (time.monotonic() - self.t0) / L.FRAME_S

    def get(self, timeout):
        try:
            f = self.q.get(timeout=min(timeout, 0.02))
        except queue.Empty:
            # канал молчит: тишина, но только догоняя настоящее время
            if self._due() - self.n > self.LAG_S / L.FRAME_S:
                self.n += 1
                return self.silence
            raise
        if f is not None:
            self.n = max(self.n + 1, int(self._due()) - int(1.0 / L.FRAME_S))
        return f

    def ready(self):
        out = []
        while True:
            try:
                f = self.q.get_nowait()
            except queue.Empty:
                return out
            if f is None:
                self.q.put(None)
                return out
            self.n += 1
            out.append(f)

    def error_text(self):
        return "канал звука с телефона закрыт"

    def stop(self):
        pass


# ------------------------------------------------------------------------------- VAD и звук
class StreamVad:
    """Silero VAD кадр за кадром: 64 отсчёта контекста + 512 новых, состояние h/c."""

    def __init__(self):
        import numpy as np
        import onnxruntime
        from faster_whisper.utils import get_assets_path

        self.np = np
        opts = onnxruntime.SessionOptions()
        opts.inter_op_num_threads = 1
        opts.intra_op_num_threads = 1
        opts.log_severity_level = 4
        self.sess = onnxruntime.InferenceSession(
            os.path.join(get_assets_path(), "silero_vad_v6.onnx"),
            providers=["CPUExecutionProvider"], sess_options=opts)
        self.reset()

    def reset(self):
        np = self.np
        self.h = np.zeros((1, 1, 128), dtype="float32")
        self.c = np.zeros((1, 1, 128), dtype="float32")
        self.ctx = np.zeros(64, dtype="float32")

    def __call__(self, x):
        np = self.np
        inp = np.concatenate([self.ctx, x]).reshape(1, -1).astype("float32")
        out, self.h, self.c = self.sess.run(None, {"input": inp, "h": self.h, "c": self.c})
        self.ctx = x[-64:]
        return float(out.reshape(-1)[0])


def dbfs(x, np):
    rms = float(np.sqrt(np.mean(x * x))) if len(x) else 0.0
    return 20 * np.log10(rms) if rms > 1e-9 else -120.0


# ------------------------------------------------------------------------------- распознавание
class Recognizer:
    def __init__(self, cfg, model_path, device, compute):
        from faster_whisper import WhisperModel
        import numpy as np

        self.np = np
        self.cfg = cfg
        self.model = WhisperModel(model_path, device=device, compute_type=compute,
                                  cpu_threads=4, num_workers=1, local_files_only=True)

    def warmup(self):
        segs, _ = self.model.transcribe(self.np.zeros(L.RATE, dtype="float32"),
                                        language=self.cfg["language"], beam_size=1,
                                        vad_filter=False, condition_on_previous_text=False)
        for _ in segs:
            pass

    def __call__(self, pcm, prompt):
        np = self.np
        cfg = self.cfg
        audio = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
        t = time.monotonic()
        segments, info = self.model.transcribe(
            audio, language=cfg["language"] or None, task="transcribe",
            beam_size=int(cfg["beam_size"]),
            temperature=list(cfg["temperature"]),
            condition_on_previous_text=bool(cfg["condition_on_previous_text"]),
            compression_ratio_threshold=float(cfg["compression_ratio_threshold"]),
            log_prob_threshold=float(cfg["logprob_threshold"]),
            no_speech_threshold=float(cfg["no_speech_threshold"]),
            initial_prompt=prompt or None,
            vad_filter=True,
            vad_parameters={"threshold": float(cfg["whisper_vad_threshold"]),
                            "min_speech_duration_ms": 200,
                            "min_silence_duration_ms": int(cfg["whisper_vad_min_silence_ms"]),
                            "speech_pad_ms": int(cfg["whisper_vad_speech_pad_ms"])},
            without_timestamps=True)
        out = [{"text": s.text, "avg_logprob": float(s.avg_logprob),
                "no_speech_prob": float(s.no_speech_prob),
                "compression_ratio": float(s.compression_ratio)} for s in segments]
        return {"segments": out, "seconds": round(time.monotonic() - t, 3),
                "audio_s": round(len(audio) / L.RATE, 2),
                "language": info.language}


class FakeRecognizer:
    """--model fake: без модели и видеокарты (проверка процесса и протокола)."""

    def __init__(self, *_a):
        pass

    def warmup(self):
        pass

    def __call__(self, pcm, prompt):
        secs = len(pcm) / 2 / L.RATE
        return {"segments": [{"text": f"проверка {secs:.1f}", "avg_logprob": -0.2,
                              "no_speech_prob": 0.01, "compression_ratio": 1.1}],
                "seconds": 0.0, "audio_s": round(secs, 2), "language": "ru"}


# ------------------------------------------------------------------------------- запись экрана
def screen_recording(pidfile):
    if not pidfile:
        return False
    try:
        with open(pidfile) as f:
            pid = f.read().split()[0]
        with open(f"/proc/{pid}/comm") as f:
            return f.read().strip() == "wf-recorder"
    except (OSError, IndexError):
        return False


# ------------------------------------------------------------------------------- главный цикл
class Worker:
    def __init__(self, a):
        self.a = a
        self.cfg = L.load_config(a.config, a.profile or None)
        self.words_paths = a.words or []
        self.words_mtime = None
        self.words = []
        self.prompt = ""
        self.cmds = queue.Queue()
        self.unmute_at = None
        self.partial = None          # (n_samples, результат) последней проверки паузы
        self.check_seq = 0
        self.source = None

    # --- словарь: перечитывается, если Хизер его дополнила
    def refresh_words(self):
        """База хозяина + её дополнения; перечитываются, когда файл изменился."""
        mt = []
        for p in self.words_paths:
            try:
                mt.append(os.stat(p).st_mtime)
            except OSError:
                mt.append(None)
        if mt != self.words_mtime:
            self.words_mtime = mt
            words = []
            for p in self.words_paths:
                for w in L.load_words(p):
                    if w not in words:
                        words.append(w)
            self.words = words
            self.prompt = L.prompt_from_words(words)

    def _stdin(self):
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                self.cmds.put(json.loads(line))
            except ValueError:
                pass
        if not self.a.file:            # демон закрыл канал (или умер) — выходим
            self.cmds.put({"op": "stop"})

    def run(self):
        if self.cfg.get("_error"):
            log(f"config: {self.cfg['_error']} — беру значения по умолчанию")
        emit({"type": "loading", "model": self.a.model_name or self.a.model})
        try:
            import numpy as np
            self.np = np
            self.vad = StreamVad()
            rec_cls = FakeRecognizer if self.a.model == "fake" else Recognizer
            self.rec = rec_cls(self.cfg, self.a.model, self.a.device, self.a.compute)
            self.rec.warmup()
        except Exception as e:  # noqa: BLE001
            msg = f"{type(e).__name__}: {str(e)[:200]}"
            low = msg.lower()
            code = "gpu" if any(k in low for k in ("cuda", "out of memory", "cublas", "cudnn",
                                                    "device")) else "model"
            emit({"type": "error", "code": code, "message": msg})
            return 2
        self.refresh_words()
        emit({"type": "ready", "model": self.a.model_name or self.a.model,
              "device": self.a.device, "compute": self.a.compute})

        if screen_recording(self.a.screenrec_pid):
            emit({"type": "recording"})
            return 0
        try:
            if self.a.file:
                self.source = FileSource(self.a.file, self.a.speed)
            elif self.a.stream_fd >= 0:
                self.source = StreamSource(self.a.stream_fd)
            else:
                self.source = MicSource(self.a.source)
            pid = self.source.start()
        except (OSError, ValueError) as e:
            emit({"type": "error", "code": "mic", "message": f"{type(e).__name__}: {e}"[:240]})
            return 2
        threading.Thread(target=self._stdin, name="stdin", daemon=True).start()
        emit({"type": "listening", "pid": pid})
        try:
            return self.loop()
        finally:
            self.source.stop()

    def loop(self):
        ep = L.Endpointer(self.cfg)
        np = self.np
        next_rec_check = 0.0
        while True:
            # команды
            while True:
                try:
                    c = self.cmds.get_nowait()
                except queue.Empty:
                    break
                op = c.get("op")
                if op == "stop":
                    emit({"type": "stopped"})
                    return 0
                if op == "mute":
                    self.unmute_at = None
                    if not ep.muted:
                        acts = ep.mute()
                        emit({"type": "muted"})
                        self.handle(ep, acts)
                elif op == "unmute":
                    tail = max(0, int(c.get("tail_ms", self.cfg["echo_tail_ms"])))
                    self.unmute_at = time.monotonic() + tail / 1000
                elif op == "hold":
                    on = c.get("on")
                    on = (not ep.held) if on is None else bool(on)
                    emit({"type": "held" if on else "released"})
                    self.handle(ep, ep.hold(on))
                elif op == "send_now":
                    self.handle(ep, ep.send_now())
            if self.unmute_at is not None and time.monotonic() >= self.unmute_at:
                self.unmute_at = None
                ep.unmute()
                self.vad.reset()
                emit({"type": "unmuted"})
            now = time.monotonic()
            if now >= next_rec_check:
                next_rec_check = now + 0.25
                if screen_recording(self.a.screenrec_pid):
                    emit({"type": "recording"})        # звук выброшен, ничего не распознано
                    return 0
            # кадр
            try:
                frame = self.source.get(timeout=0.05)
            except queue.Empty:
                continue
            if frame is None:
                if self.a.stream_fd >= 0:          # демон закрыл канал — тихо выходим
                    emit({"type": "stopped"})
                    return 0
                if self.a.file:
                    self.handle(ep, ep.send_now())
                    emit({"type": "stopped"})
                    return 0
                err = self.source.error_text()
                emit({"type": "error", "code": "mic",
                      "message": ("parec завершился" + (f": {err}" if err else ""))[:240]})
                return 2
            self.process(ep, frame)

    def process(self, ep, frame):
        if ep.muted:
            return                                      # её голос — кадр выброшен
        np = self.np
        x = np.frombuffer(frame, dtype=np.int16).astype(np.float32) / 32768.0
        prob = self.vad(x)
        self.handle(ep, ep.feed(frame, prob, dbfs(x, np)))

    def handle(self, ep, acts):
        for act in acts:
            kind = act[0]
            if kind == "start":
                emit({"type": "speech_start"})
            elif kind == "check":
                n = act[1]
                self.check_seq += 1
                seq = self.check_seq
                res = self.recognize(bytes(ep.audio[:n * 2]))
                if res is None:
                    return
                self.partial = (n, res)
                text, _unsure, _why = L.clean(res["segments"], self.cfg, self.words)
                # пока распознавали, он мог продолжить: сначала догнать пришедшие кадры
                for f in self.source.ready():
                    self.process(ep, f)
                if seq == self.check_seq:           # вложенной проверки не было — решать
                    self.handle(ep, ep.verdict(text))
            elif kind == "waiting_more":
                emit({"type": "waiting_more"})
            elif kind == "final":
                n = act[1]
                pcm = ep.take(n)
                if self.partial and self.partial[0] == n:
                    res = self.partial[1]
                else:
                    res = self.recognize(pcm)
                self.partial = None
                del pcm                                  # звук больше не нужен
                if res is None:
                    continue
                text, unsure, why = L.clean(res["segments"], self.cfg, self.words)
                if text:
                    emit({"type": "transcript", "text": text, "unsure": unsure,
                          "audio_s": res["audio_s"], "asr_s": res["seconds"],
                          "language": res.get("language", "")})
                else:
                    emit({"type": "dropped", "reason": why, "audio_s": res["audio_s"]})
            elif kind == "drop":
                self.partial = None
                emit({"type": "dropped", "reason": act[1]})
            elif kind == "idle":
                emit({"type": "idle"})
            elif kind == "hold_expired":
                emit({"type": "hold_expired"})
            elif kind == "released":
                emit({"type": "released"})

    def recognize(self, pcm):
        self.refresh_words()
        try:
            return self.rec(pcm, self.prompt)
        except Exception as e:  # noqa: BLE001 — видеокарта отвалилась, памяти не хватило
            emit({"type": "error", "code": "gpu", "message": f"{type(e).__name__}: {str(e)[:200]}"})
            os._exit(2)


def main(argv=None):
    _pdeathsig(signal.SIGTERM)                  # умер демон — умираем и мы (и parec)
    if os.getppid() == 1:                       # демон умер раньше, чем мы успели
        return 1
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", required=True, help="путь к локальной модели или «fake»")
    ap.add_argument("--model-name", default="")
    ap.add_argument("--device", default="cuda")
    ap.add_argument("--compute", default="float16")
    ap.add_argument("--source", default="", help="источник PipeWire (пусто — по умолчанию)")
    ap.add_argument("--file", default="", help="WAV вместо микрофона (проверки)")
    ap.add_argument("--speed", type=float, default=0.0, help="для --file: 1 — в реальном времени")
    ap.add_argument("--config", default="")
    ap.add_argument("--words", action="append", default=[],
                    help="словарь (можно несколько: база, потом её дополнения)")
    ap.add_argument("--screenrec-pid", default="")
    ap.add_argument("--stream-fd", type=int, default=-1,
                    help="PCM 16 кГц из этого fd (звук с телефона) вместо микрофона")
    ap.add_argument("--profile", default="", help="phone — пороги для звука с телефона")
    a = ap.parse_args(argv)
    a.config = a.config or None
    return Worker(a).run()


if __name__ == "__main__":
    sys.exit(main())
