"""Озвучка по предложениям: говорить, пока ответ ещё пишется.

Раньше: весь ответ → один запрос в ElevenLabs → весь звук → mpv. От конца ответа до первого
звука проходило время синтеза всего текста (у длинных ответов — около 10 с).
Теперь:
  * SentenceChunker режет приходящий текст на предложения (без разрезов в сокращениях,
    числах, многоточиях, ссылках и блоках кода; очень короткие склеиваются с соседними;
    теги [softly] и т. п. остаются в том куске, к которому относятся — тег в начале
    предложения едет с ним);
  * SpeechSession шлёт куски в TTS по мере готовности (не больше двух запросов сразу) и
    пишет звук в один непрерывный поток PCM в mpv строго по порядку, даже если куски
    синтезировались не по порядку; на стыках — короткие затухания, чтобы не было щелчков;
  * сброс (новое сообщение, голос выключен, запись экрана) — cancel(): запросы прерываются,
    mpv гасится.

Здесь нет сети и ключей: синтез (synth) и проигрыватель (player) передаются снаружи —
в тестах это подделки.
"""

from __future__ import annotations

import array
import asyncio
import logging
import re
import time
from typing import Awaitable, Callable

log = logging.getLogger("heather.speech")

RATE = 44100                 # PCM s16le, моно
MIN_LETTERS = 25             # кусок короче — склеивается со следующим предложением
FADE_SAMPLES = int(RATE * 0.004)   # 4 мс затухания на краях куска

# сокращения (без точки, в нижнем регистре): точка после них — не конец предложения
ABBR = {
    "т", "е", "д", "п", "др", "пр", "см", "ср", "стр", "рис", "табл", "гл", "ч", "г", "гг",
    "в", "вв", "ул", "пер", "д", "кв", "им", "тыс", "млн", "млрд", "руб", "коп", "долл",
    "мин", "сек", "макс", "мм", "см", "км", "кг", "напр", "т.е", "т.д", "т.п", "англ", "рус",
    "e", "g", "i", "vs", "etc", "mr", "mrs", "ms", "dr", "st", "no", "approx", "inc", "ltd",
}
_TAG = re.compile(r"\[[^\[\]\n]{1,40}\]")
_LETTER = re.compile(r"[^\W\d_]")
_CLOSERS = "»\"'”’)]"
_WORD_BEFORE = re.compile(r"([^\W\d_]+|\d+)$")
# сокращения, которыми предложение часто и кончается: «и т.д.», «и т. п.», «и др.»
_FINAL_ABBR = re.compile(r"(т\.\s?[дп]|\bи\s(др|пр))$", re.I)


def letters(text: str) -> int:
    """Сколько букв в тексте без тегов голоса."""
    return len(_LETTER.findall(_TAG.sub("", text)))


def _starts_new_sentence(ch: str) -> bool:
    """После «. » — новое предложение, если дальше заглавная, тег, кавычка, цифра, тире,
    эмодзи. Строчная буква или знак препинания — продолжение (сокращение, «т. е. …»)."""
    if ch.isalpha():
        return ch.isupper()
    return ch not in ",;:)" and not ch.isspace()


def find_boundaries(text: str, start: int, final: bool) -> list[int]:
    """Концы предложений (индекс после последнего символа предложения) в text[start:].
    Если не ясно, что идёт дальше (текст ещё пишется) — сканирование останавливается."""
    out: list[int] = []
    n = len(text)
    in_code = text.count("```", 0, start) % 2 == 1
    depth = 0                                     # внутри [ ] или ( ) — не режем
    i = start
    while i < n:
        if text.startswith("```", i):
            in_code = not in_code
            i += 3
            continue
        c = text[i]
        if in_code:
            i += 1
            continue
        if c in "[(":
            depth += 1
        elif c in "])" and depth:
            depth -= 1
        if c == "\n":                         # строка кончилась — незакрытая скобка не держит
            depth = 0
            out.append(i + 1)
            i += 1
            continue
        if c in ".!?…" and depth == 0:
            j = i
            while j < n and text[j] in ".!?…":
                j += 1
            punct = text[i:j]
            k = j
            while k < n and text[k] in _CLOSERS:
                k += 1
            m = k
            while m < n and text[m] in " \t":
                m += 1
            if m >= n:                             # дальше пока ничего
                if final:
                    out.append(k)
                break
            if m == k:                             # без пробела: 3.14, т.е, ссылка, «…»
                i = j
                continue
            nxt = text[m]
            if nxt == "\n":
                out.append(k)
                i = k
                continue
            if punct == ".":
                w = _WORD_BEFORE.search(text, 0, i)
                word = w.group(1) if w else ""
                abbr = word.lower() in ABBR or (len(word) == 1 and word.isalpha()) or word.isdigit()
                final_abbr = bool(_FINAL_ABBR.search(text[max(0, i - 8):i])) and nxt.isupper()
                if abbr and not final_abbr:
                    i = j                          # сокращение, инициал, «1.» в списке
                    continue
            if _starts_new_sentence(nxt):
                out.append(k)
                i = k
                continue
            i = j
            continue
        i += 1
    return out


class SentenceChunker:
    """feed(весь текст на сейчас) → новые готовые куски; finish() → остаток."""

    def __init__(self, min_letters: int = MIN_LETTERS):
        self.min = min_letters
        self.text = ""
        self.pos = 0
        self.pending = ""

    def feed(self, text: str) -> list[str]:
        if not text.startswith(self.text[:self.pos]):
            # начало ответа переписалось (бывает при повторе) — продолжаем с общего начала
            k = 0
            while k < min(self.pos, len(text)) and text[k] == self.text[k]:
                k += 1
            self.pos = k
            self.pending = ""
        self.text = text
        return self._take(final=False)

    def finish(self) -> list[str]:
        return self._take(final=True)

    def _take(self, final: bool) -> list[str]:
        out = []
        for b in find_boundaries(self.text, self.pos, final):
            self.pending += self.text[self.pos:b]
            self.pos = b
            if letters(self.pending) >= self.min:
                out.append(self.pending)
                self.pending = ""
        if final:
            self.pending += self.text[self.pos:]
            self.pos = len(self.text)
            if self.pending.strip():
                out.append(self.pending)
            self.pending = ""
        return [c.strip() for c in out if c.strip()]


def fade(pcm: bytes, samples: int = FADE_SAMPLES) -> bytes:
    """Линейные затухания на краях куска (s16le моно): стыки без щелчков."""
    a = array.array("h")
    a.frombytes(pcm[: len(pcm) - len(pcm) % 2])
    n = len(a)
    k = min(samples, n // 2)
    for i in range(k):
        g = i / k
        a[i] = int(a[i] * g)
        a[n - 1 - i] = int(a[n - 1 - i] * g)
    return a.tobytes()


class Player:
    """Интерфейс проигрывателя: start(), write(pcm), close() — доиграть и выйти, kill()."""

    async def start(self) -> None: ...
    async def write(self, pcm: bytes) -> None: ...
    async def close(self) -> None: ...
    def kill(self) -> None: ...


class MpvPcmPlayer(Player):
    """Один процесс mpv на всю реплику: сырой PCM из stdin, без пауз между кусками.
    volume — громкость mpv, 0–100 % (ползунок «мой голос»). Аргумент --title=heather-voice
    не трогать: по нему модуль music-player узнаёт её голос и приглушает музыку."""

    def __init__(self, volume: int = 100):
        self.volume = max(0, min(100, int(volume)))

    async def start(self) -> None:
        self.proc = await asyncio.create_subprocess_exec(
            "mpv", "--no-video", "--really-quiet", "--no-terminal", "--audio-display=no",
            "--title=heather-voice", f"--volume={self.volume}",
            "--demuxer=rawaudio", "--demuxer-rawaudio-format=s16le",
            f"--demuxer-rawaudio-rate={RATE}", "--demuxer-rawaudio-channels=1", "--cache=no",
            "-", stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL)

    async def write(self, pcm: bytes) -> None:
        assert self.proc.stdin
        self.proc.stdin.write(pcm)
        await self.proc.stdin.drain()

    async def close(self) -> None:
        if self.proc.stdin and not self.proc.stdin.is_closing():
            self.proc.stdin.close()
        await self.proc.wait()

    def kill(self) -> None:
        if getattr(self, "proc", None) and self.proc.returncode is None:
            try:
                self.proc.kill()
            except ProcessLookupError:
                pass


class SpeechSession:
    """Одна реплика вслух. feed(текст на сейчас) по ходу ответа, finish() в конце,
    cancel() — сброс. synth(текст) → PCM; clean(сырой кусок) → текст для озвучки."""

    def __init__(self, synth: Callable[[str], Awaitable[bytes]], player: Player,
                 clean: Callable[[str], str], concurrency: int = 2,
                 clock: Callable[[], float] = time.monotonic,
                 before_audio: Callable[[], Awaitable[bool]] | None = None,
                 on_audio_start: Callable[[], None] | None = None,
                 on_audio_end: Callable[[bool], None] | None = None,
                 shape: Callable[[bytes], bytes] | None = fade):
        """before_audio — дождаться права говорить (False — не говорить вовсе);
        on_audio_start/on_audio_end(отменена ли) — вокруг звука: голосовой разговор
        глушит микрофон, пока она говорит. on_audio_end зовётся ровно один раз и только
        если был on_audio_start."""
        self.synth = synth
        self.player = player
        self.shape = shape                  # PCM — затухания на стыках; MP3 для телефона — как есть
        self.clean = clean
        self.clock = clock
        self.before_audio = before_audio
        self.on_audio_start = on_audio_start
        self.on_audio_end = on_audio_end
        self.audio_started = False
        self.chunker = SentenceChunker()
        self.sem = asyncio.Semaphore(concurrency)
        self.jobs: list[asyncio.Task] = []
        self.texts: list[str] = []
        self.more = asyncio.Event()
        self.done_feeding = False
        self.cancelled = False
        self.t_end: float | None = None
        self.t_first: float | None = None
        self.player_ready = asyncio.create_task(player.start())
        self.task = asyncio.create_task(self._play())

    # --- текст
    def feed(self, text: str) -> None:
        if self.cancelled or self.done_feeding:
            return
        for chunk in self.chunker.feed(text):
            self._add(chunk)

    def finish(self) -> None:
        if self.cancelled or self.done_feeding:
            return
        for chunk in self.chunker.finish():
            self._add(chunk)
        self.done_feeding = True
        self.t_end = self.clock()
        self.more.set()

    def _add(self, raw: str) -> None:
        spoken = self.clean(raw)
        if letters(spoken) == 0:
            return                       # только тег, эмодзи или «—» — нечего говорить
        self.texts.append(spoken)
        self.jobs.append(asyncio.create_task(self._synth(spoken)))
        self.more.set()

    async def _synth(self, text: str) -> bytes:
        async with self.sem:
            return await self.synth(text)

    # --- звук
    async def _play(self) -> None:
        idx = 0
        played = 0
        try:
            while True:
                while idx >= len(self.jobs):
                    if self.done_feeding:
                        return
                    self.more.clear()
                    await self.more.wait()
                try:
                    pcm = await self.jobs[idx]
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # noqa: BLE001 — один кусок не вышел, остальные звучат
                    log.warning("голос: кусок %d не синтезирован: %s", idx + 1, e)
                    idx += 1
                    continue
                idx += 1
                if not self.audio_started:
                    if self.before_audio is not None and not await self.before_audio():
                        log.info("голос: реплика не прозвучала — хозяин говорил слишком долго")
                        self.cancelled = True
                        return
                    # между проверкой и отметкой нет await: отмена не застанет середину
                    self.audio_started = True
                    if self.on_audio_start is not None:
                        self.on_audio_start()
                try:
                    await self.player_ready
                    if self.t_first is None:
                        self.t_first = self.clock()
                    await self.player.write(self.shape(pcm) if self.shape else pcm)
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # noqa: BLE001 — mpv не запустился или закрылся
                    log.warning("голос: проигрыватель: %s", e)
                    self.cancelled = True
                    return
                played += 1
        finally:
            if self.cancelled:
                self.player.kill()
            else:
                try:
                    await self.player_ready
                    await self.player.close()       # mpv доиграл звук до конца
                except BaseException:  # noqa: BLE001 — и отмена посреди закрытия
                    self.player.kill()
                    if not self.cancelled:
                        self.cancelled = True
                    self._audio_end()
                    raise
                self._report(played)
            self._audio_end()

    def _audio_end(self) -> None:
        if self.audio_started and self.on_audio_end is not None:
            cb, self.on_audio_end = self.on_audio_end, None     # ровно один раз
            try:
                cb(self.cancelled)
            except Exception:  # noqa: BLE001
                log.exception("голос: on_audio_end")

    def _report(self, played: int) -> None:
        if not played or self.t_end is None or self.t_first is None:
            return
        d = self.t_first - self.t_end
        when = (f"через {d:.2f} с после конца ответа" if d >= 0
                else f"за {-d:.2f} с до конца ответа")
        log.info("голос: %d кусков, первый звук %s", len(self.texts), when)

    def cancel(self) -> None:
        if self.cancelled:
            return
        self.cancelled = True
        for j in self.jobs:
            j.cancel()
        self.task.cancel()
        self.player_ready.cancel()
        self.player.kill()

    @property
    def first_sound_after_end(self) -> float | None:
        """Сколько секунд от конца ответа до первого звука (минус — до конца ответа)."""
        if self.t_end is None or self.t_first is None:
            return None
        return self.t_first - self.t_end
