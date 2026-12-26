"""Optional ElevenLabs speech synthesis and local audio playback."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import struct
import urllib.error
import urllib.request
import wave
from pathlib import Path
from typing import Awaitable, Callable

from . import config
from . import inline_img
from .speech import RATE, MpvPcmPlayer, Player, SpeechSession

log = logging.getLogger("heather.voice")

API = "https://api.elevenlabs.io/v1"
MODEL = "eleven_v4_turbo"
VOICE_ID = config.load_secrets().get("ELEVENLABS_VOICE_ID", "").strip()
LANGUAGE = "ru"
VOICE_SETTINGS = {"stability": 0.45, "similarity_boost": 0.75}
TEXT_MAX = 2500
_TAG_RE = re.compile(r"\[([^\[\]\n]{1,40})\]")
# тег голоса: латиница, пробелы и дефис, от 2 до 40 знаков, с буквы ([x] из списка дел и [i] из
# кода — не теги). Двоеточие, цифры, кириллица, слэш — не тег: [img:…], [вложение: …], [голосом]
_VOICE_TAG_RE = re.compile(r"[a-z][a-z \-]{1,39}")
# в окне: тег не прячется, если за ним «(» — это подпись ссылки [GitHub](https://…)
_SHOW_TAG_RE = re.compile(r"\[([^\[\]\n]{1,40})\](?!\()")
# Сохраняем пробелы и скобки внутри кода и в путях к картинкам.
_LITERAL_RE = re.compile(r"```.*?(?:```|\Z)|`[^`\n]*`|" + inline_img.MARK_RE.pattern, re.S | re.I)
_LONG_BRACKETS_RE = re.compile(r"\[[^\[\]\n]{41,400}\]")
_EMOJI_RE = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u200D]")


def _is_voice_tag(s: str) -> bool:
    """Английский тег голоса ElevenLabs — любой, не только из списка VOICE_TAGS."""
    s = s.strip().lower()
    return bool(_VOICE_TAG_RE.fullmatch(s)) and "  " not in s


def _hide_tags(t: str) -> str:
    return _SHOW_TAG_RE.sub(lambda m: "" if _is_voice_tag(m.group(1)) else m.group(0), t)


def display_text(text: str) -> str:
    """Текст для окна: без тегов голоса; прочие [скобки], подписи ссылок и код не трогаем."""
    t = text or ""
    out, pos = [], 0

    def clean(s: str) -> str:
        s = re.sub(r"[ \t]{2,}", " ", _hide_tags(s))
        return re.sub(r"\n[ \t]+", "\n", s)

    for m in _LITERAL_RE.finditer(t):
        out.append(clean(t[pos:m.start()]))
        out.append(m.group(0))
        pos = m.end()
    out.append(clean(t[pos:]))
    return "".join(out).strip()


def speech_text(text: str) -> str:
    """Текст для озвучки: без кода, ссылок и markdown; из [скобок] — только теги голоса."""
    t = inline_img.strip(text or "")                             # картинки вслух не читаются
    t = re.sub(r"```.*?```", " (код — в чате) ", t, flags=re.S)
    t = re.sub(r"`([^`]+)`", r"\1", t)
    t = re.sub(r"\[([^\]]+)\]\((?:[^)]+)\)", r"\1", t)          # [текст](url) → текст
    t = re.sub(r"https?://\S+", " (ссылка в чате) ", t)
    t = re.sub(r"[*_~#>]+", "", t)
    t = _EMOJI_RE.sub("", t)                                     # эмодзи вслух не читаются
    t = _TAG_RE.sub(lambda m: f"[{m.group(1).strip().lower()}]"
                    if _is_voice_tag(m.group(1)) else "", t)
    t = _LONG_BRACKETS_RE.sub("", t)                             # длинные [скобки] — тоже не вслух
    t = re.sub(r"[ \t]{2,}", " ", t)
    lines = [ln.strip(" -•\t") for ln in t.splitlines()]
    t = "\n".join(ln for ln in lines if ln)
    return t[:TEXT_MAX]


class VoiceError(Exception):
    pass


PHONE_FORMAT = "mp3_22050_32"     # в наушники по Bluetooth (профиль звонка, 16 кГц) — с запасом


def _synthesize(key: str, text: str, fmt: str = "mp3_44100_128") -> bytes:
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", VOICE_ID):
        raise VoiceError("Задайте ELEVENLABS_VOICE_ID в config/secrets.env")
    body = {"text": text, "model_id": MODEL, "language_code": LANGUAGE,
            "voice_settings": VOICE_SETTINGS}
    req = urllib.request.Request(
        f"{API}/text-to-speech/{VOICE_ID}?output_format={fmt}",
        data=json.dumps(body).encode(), method="POST",
        headers={"xi-api-key": key, "Content-Type": "application/json", "Accept": "audio/mpeg",
                 "User-Agent": "heather-desktop/1.0"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler(
        {"https": config.ELEVEN_PROXY, "http": config.ELEVEN_PROXY} if config.ELEVEN_PROXY else None))
    try:
        with opener.open(req, timeout=90) as resp:
            data = resp.read(30 * 1024 * 1024)
    except urllib.error.HTTPError as e:
        raise VoiceError(f"ElevenLabs HTTP {e.code}: {e.read()[:300].decode('utf-8', 'replace')}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise VoiceError(f"нет связи с ElevenLabs: {e}") from None
    if not data:
        raise VoiceError("пустой ответ ElevenLabs")
    return data


async def synth_pcm(key: str, text: str) -> bytes:
    """Текст → PCM s16le моно 44,1 кГц. Тот же mp3 128k от той же модели, что и раньше
    (качество не меняется), декодируется ffmpeg — чтобы куски шли в один поток без стыков."""
    mp3 = await asyncio.to_thread(_synthesize, key, text)
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-threads", "1", "-i", "pipe:0",
        "-f", "s16le", "-ac", "1", "-ar", str(RATE), "pipe:1",
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE)
    out, err = await proc.communicate(mp3)
    if proc.returncode != 0 or not out:
        raise VoiceError(f"ffmpeg: {err.decode('utf-8', 'replace')[-200:]}")
    return out


async def synth_mp3(key: str, text: str, fmt: str = PHONE_FORMAT) -> bytes:
    """Текст → MP3 как его отдал ElevenLabs (для телефона: без перекодирования)."""
    return await asyncio.to_thread(_synthesize, key, text, fmt)


class Voice:
    def __init__(self):
        self.key = config.load_secrets().get("ELEVENLABS_API_KEY", "") if VOICE_ID else ""
        self.session: SpeechSession | None = None        # последняя начатая реплика
        self.sessions: list[SpeechSession] = []          # все незавершённые (очередь)
        # Голосовой разговор (ядро ставит): gate — дождаться, пока хозяин договорит;
        # on_audio_start/on_audio_end(отменено) — глушить микрофон, пока звучит её голос.
        self.gate: Callable[[], Awaitable[bool]] | None = None
        self.on_audio_start: Callable[[], None] | None = None
        self.on_audio_end: Callable[[bool], None] | None = None
        # Разговор с телефона (ядро ставит): фабрика проигрывателя на телефоне. Пока она
        # есть, её голос звучит в наушниках, а не в колонках компьютера.
        self.remote_player: Callable[[], Player] | None = None
        self.volume = 100                                # % в колонках (ядро ставит из prefs)
        self.chime_path = config.STATE / "chime.wav"
        if not self.chime_path.exists():
            make_chime(self.chime_path)
        if not self.key:
            log.warning("нет ELEVENLABS_API_KEY или ELEVENLABS_VOICE_ID в %s — голос выключен", config.SECRETS)

    @property
    def available(self) -> bool:
        return bool(self.key)

    @property
    def speaking(self) -> bool:
        """Есть реплика, которая звучит или ждёт очереди."""
        return any(not s.task.done() for s in self.sessions)

    def begin(self, queue: bool = False,
              remote: Callable[[], Player] | None = None) -> SpeechSession | None:
        """Начать реплику вслух: дальше session.feed(текст на сейчас) по ходу ответа и
        session.finish() в конце. Предыдущая реплика прерывается — или, при queue=True
        (голосовой разговор), договаривается, и новая звучит после неё."""
        if not queue:
            self.stop()
        if not self.key:
            return None
        key = self.key
        prev = [s for s in self.sessions if not s.task.done()]

        async def before() -> bool:
            if prev:                                     # очередь: сначала договорить прежнее
                await asyncio.wait([s.task for s in prev])
            gate = self.gate
            return await gate() if gate is not None else True

        remote = remote or self.remote_player        # remote — разовый: хозяин пишет с телефона
        if remote is not None:
            s = SpeechSession(lambda t: synth_mp3(key, t), remote(), speech_text,
                              before_audio=before, on_audio_start=self._audio_start,
                              on_audio_end=self._audio_end, shape=None)
        else:
            s = SpeechSession(lambda t: synth_pcm(key, t), MpvPcmPlayer(self.volume), speech_text,
                              before_audio=before, on_audio_start=self._audio_start,
                              on_audio_end=self._audio_end)
        self.sessions = prev + [s]
        self.session = s
        return s

    def _audio_start(self) -> None:
        if self.on_audio_start is not None:
            self.on_audio_start()

    def _audio_end(self, cancelled: bool) -> None:
        if self.on_audio_end is not None:
            self.on_audio_end(cancelled)

    def speak(self, text: str, queue: bool = False,
              remote: Callable[[], Player] | None = None) -> None:
        """Озвучить готовый текст целиком (по предложениям, как и потоковый ответ)."""
        s = self.begin(queue=queue, remote=remote)
        if s:
            s.feed(text)
            s.finish()

    def stop(self) -> None:
        """Сбросить всю очередь озвучки: новое сообщение, голос выключен, запись экрана,
        «замолчи»."""
        for s in self.sessions:
            s.cancel()
        if self.session is not None and self.session not in self.sessions:
            self.session.cancel()
        self.sessions = []
        self.session = None

    async def chime(self, volume: float) -> None:
        if self.remote_player is not None:
            return                           # разговор идёт в наушниках — колонки молчат
        self._audio_start()                  # колокольчик тоже звук из колонок
        try:
            p = await asyncio.create_subprocess_exec(
                "pw-play", f"--volume={max(0.05, min(volume, 1.0)):.2f}", str(self.chime_path),
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            await asyncio.wait_for(p.wait(), 10)
        except (OSError, asyncio.TimeoutError) as e:
            log.debug("звук уведомления: %s", e)
        finally:
            self._audio_end(False)


def make_chime(path: Path) -> None:
    """Мягкий колокольчик: две ноты (ми и си второй октавы), тихо, с плавным затуханием."""
    rate = 48000
    notes = [(659.25, 0.0), (987.77, 0.13)]       # E5, B5
    dur = 1.15
    n = int(rate * dur)
    samples = [0.0] * n
    for freq, start in notes:
        s0 = int(start * rate)
        for i in range(s0, n):
            t = (i - s0) / rate
            env = min(1.0, t / 0.008) * math.exp(-t * 4.2)         # мягкая атака, затухание
            v = (math.sin(2 * math.pi * freq * t)
                 + 0.32 * math.sin(2 * math.pi * freq * 2.0 * t) * math.exp(-t * 3)
                 + 0.12 * math.sin(2 * math.pi * freq * 3.01 * t) * math.exp(-t * 6))
            samples[i] += v * env
    peak = max(abs(x) for x in samples) or 1.0
    gain = 0.22 / peak                               # около −13 дБFS: тихо, не пугает
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"".join(struct.pack("<h", int(max(-1, min(1, x * gain)) * 32767))
                               for x in samples))
