"""Голосовой разговор: логика без звука, модели и процессов.

Здесь то, что решает, где кончилась реплика хозяина и что из распознанного показывать:
  * Endpointer — конечный автомат по кадрам 32 мс (вероятность речи от Silero VAD и
    громкость): кольцевой буфер ~1 с до начала речи, начало и конец реплики, паузы внутри
    одной мысли, «подожди» (hold), «отправить сейчас», глушение на время её голоса;
  * unfinished() — похоже ли, что фраза оборвана (на «э», «ну», «и», запятой…): тогда
    ждём дольше;
  * clean() — фильтры против выдуманного whisper: стоп-лист галлюцинаций, пороги
    уверенности, зацикливание, «только словарь»; сомнительное помечается, а не выбрасывается;
  * load_words() / prompt_from_words() — словарь имён, который Хизер может дополнять.

Модуль импортирует и демон (системный Python), и процесс распознавания (Python 3.11 из
whisperx-pipe), поэтому только стандартная библиотека и синтаксис не новее 3.9.
"""

from __future__ import annotations

import json
import re
from collections import deque
from pathlib import Path
from typing import Dict, List, Optional, Tuple

RATE = 16000
FRAME = 512                         # отсчётов в кадре Silero (32 мс при 16 кГц)
FRAME_S = FRAME / RATE

# Значения по умолчанию. Хозяин меняет их в config/listen.json (там те же ключи);
# test_listen_logic сверяет, что файл и эти значения не разошлись.
DEFAULTS: Dict = {
    "whisper_python": "~/.local/share/heather/speech/.venv/bin/python",
    "hf_hub": "~/.cache/huggingface/hub",
    "model": "large-v3-turbo",          # имя или путь к локальной модели faster-whisper
    "device": "cuda",
    "compute_type": "float16",
    "beam_size": 5,
    "language": "ru",
    "min_free_vram_mib": 2600,          # меньше свободно — «видеокарта занята» (turbo fp16 берёт ~2,3 ГБ)
    # --- начало и конец речи (Silero VAD, кадры по 32 мс)
    "vad_start": 0.6,
    "vad_continue": 0.35,
    "start_frames": 3,
    "preroll_s": 1.0,
    "min_speech_s": 0.3,
    "end_pause_s": 1.0,
    "max_pause_s": 2.5,
    "tail_keep_s": 0.3,
    "max_utterance_s": 90,
    "hold_max_s": 180,
    "echo_tail_ms": 400,
    "hush_tail_ms": 150,
    "speech_gate_timeout_s": 45,
    "min_speech_dbfs": -28.0,
    # чужие потоки с микрофона, которые не считаются «микрофон занят» (индикаторы уровня)
    "mic_busy_ignore": ["heather-ears", "Peak detect", "pavucontrol", "PulseAudio Volume Control"],
    # --- VAD внутри faster-whisper (vad_filter) — чтобы в модель не шла тишина
    "whisper_vad_threshold": 0.4,
    "whisper_vad_min_silence_ms": 500,
    "whisper_vad_speech_pad_ms": 300,
    # --- против галлюцинаций
    "temperature": [0.0, 0.2, 0.4, 0.6, 0.8, 1.0],
    "condition_on_previous_text": False,
    "compression_ratio_threshold": 2.4,
    "logprob_threshold": -1.0,
    "no_speech_threshold": 0.6,
    "uncertain_logprob": -0.6,          # ниже — «[неуверенно]»
    "uncertain_no_speech": 0.35,        # выше — «[неуверенно]»
    "loop_repeats_word": 4,             # одно слово подряд столько раз — зацикливание
    "loop_repeats_phrase": 3,           # фраза из 2–4 слов подряд столько раз — тоже
    "loop_min_words": 8,                # короче — не зацикливание («нет нет нет нет» — это он)
    # слова, на которых фраза явно не кончена (плюс запятая, тире, многоточие в конце)
    "unfinished_words": [
        "э", "ээ", "эээ", "э-э", "э-э-э", "эм", "эмм", "м", "мм", "ммм", "ну", "и", "а", "но",
        "или", "что", "чтобы", "потому", "если", "когда", "как", "где", "который", "которая",
        "которое", "которые", "в", "во", "на", "с", "со", "к", "ко", "по", "за", "из", "у", "о",
        "об", "от", "до", "для", "при", "про", "через", "типа", "то", "есть", "значит",
        "and", "or", "but", "the", "a", "an", "to", "of", "in", "on", "with", "for", "uh", "um"],
    # то, что whisper «слышит» в тишине и шуме. Фраза целиком (после нормализации:
    # строчные, ё→е, без знаков); «*» в конце — всё, что начинается так.
    "stoplist": [
        "продолжение следует*", "субтитры сделал*", "субтитры делал*", "субтитры создавал*",
        "субтитры подготовил*", "субтитры подогнал*", "редактор субтитров*",
        "спасибо за просмотр*", "спасибо за внимание", "подписывайтесь на канал*",
        "ставьте лайки*", "до новых встреч", "всем пока", "до свидания", "спасибо", "пока",
        "угу", "ага", "аплодисменты", "музыка", "смех", "шум", "тишина", "динамичная музыка*",
        "веселая музыка*", "спокойная музыка*", "грустная мелодия*",
        "thank you", "thanks for watching*", "thank you for watching*", "you", "bye",
        "music", "applause", "laughter", "silence", "subtitles by*"],
}


# Звук с телефона (Bluetooth-гарнитура в режиме звонка) приходит после её шумодава и АРУ:
# громкость другая, чем у микрофона компьютера. Эти значения — поверх общих, когда уши слушают
# телефон; в config/listen.json их можно переопределить объектом "phone": {...}.
PHONE_DEFAULTS: Dict = {
    "min_speech_dbfs": -40.0,
}


def _apply(cfg: Dict, data: Dict, bad: List[str]) -> None:
    for k, v in data.items():
        if k not in DEFAULTS:
            continue
        d = DEFAULTS[k]
        num = isinstance(v, (int, float)) and not isinstance(v, bool)
        if isinstance(d, bool) or not isinstance(d, (int, float)):
            ok = type(v) is type(d)
        else:
            ok = num
            if ok:
                v = float(v) if isinstance(d, float) else int(round(v))
        if ok:
            cfg[k] = v
        else:
            bad.append(k)


def load_config(path: Optional[Path], profile: Optional[str] = None) -> Dict:
    """config/listen.json поверх значений по умолчанию; незнакомые ключи не берутся,
    испорченный файл — значения по умолчанию (и это видно в ответе: ключ "_error").
    profile="phone" — сверху ещё PHONE_DEFAULTS и объект "phone" из файла."""
    cfg = dict(DEFAULTS)
    if profile == "phone":
        cfg.update(PHONE_DEFAULTS)
    if path is None:
        return cfg
    try:
        data = json.loads(Path(path).read_text("utf-8"))
    except FileNotFoundError:
        return cfg
    except (OSError, ValueError) as e:
        cfg["_error"] = f"{path}: {e}"
        return cfg
    if not isinstance(data, dict):
        cfg["_error"] = f"{path}: ожидается объект JSON"
        return cfg
    bad: List[str] = []
    _apply(cfg, data, bad)
    if profile == "phone":
        cfg.update(PHONE_DEFAULTS)           # общие значения файла — для компьютера
        over = data.get("phone")
        if isinstance(over, dict):
            _apply(cfg, over, bad)
    if bad:
        cfg["_error"] = f"{path}: неверный тип у {', '.join(bad)} — взяты значения по умолчанию"
    return cfg


# ---------------------------------------------------------------------------- словарь
def load_words(path: Optional[Path]) -> List[str]:
    """Словарь для распознавания: строки «- слово» (после « — » можно пояснение)."""
    if path is None:
        return []
    try:
        text = Path(path).read_text("utf-8")
    except OSError:
        return []
    out: List[str] = []
    for line in text.splitlines():
        m = re.match(r"^\s*[-*]\s+(.+?)\s*$", line)
        if not m:
            continue
        word = re.split(r"\s+[—–]\s+|\s+-\s+", m.group(1), maxsplit=1)[0].strip(" `*_\"«»")
        if word and len(word) <= 60 and word not in out:
            out.append(word)
    return out[:120]


def prompt_from_words(words: List[str], limit_chars: int = 600) -> str:
    """initial_prompt для whisper: обычная русская фраза со словами словаря. Модель
    берёт из неё написание имён (Datum, kadr, Хизер) и то, что речь русская с
    английскими вставками."""
    if not words:
        return ""
    head = "Разговор с Хизер по-русски, с английскими словами. Имена: "
    body = ""
    for w in words:
        nxt = (body + ", " if body else "") + w
        if len(head) + len(nxt) + 1 > limit_chars:
            break
        body = nxt
    return head + body + "."


# ---------------------------------------------------------------------------- текст
def normalize(text: str) -> str:
    t = (text or "").lower().replace("ё", "е")
    t = re.sub(r"[^\w\s-]", " ", t)
    t = re.sub(r"(?<!\w)-|-(?!\w)", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def unfinished(text: str, words: List[str]) -> bool:
    """Похоже, что фраза оборвана: кончается запятой, тире, многоточием или словом, на
    котором мысль не кончается («э», «ну», «и», «потому что», «в»…)."""
    t = (text or "").strip()
    if not t:
        return False
    if re.search(r"(,|:|;|—|–|-|\.\.\.|…)\s*$", t):
        return True
    if re.search(r"[?!]\W*$", t):
        return False                    # «Ты где?» — вопрос кончен, хоть «где» и в списке
    toks = normalize(t).split()
    if not toks:
        return False
    if " ".join(toks[-2:]) in {"потому что", "так как", "то есть", "а еще",
                               "для того", "дело в", "например если", "и еще", "как бы",
                               "я хотел", "я хотела", "я думаю", "я имею", "в общем"}:
        return True
    last = toks[-1]
    filler = bool(re.fullmatch(r"(э+-?)+|м+|(а+-?)+|ну|эм+", last))
    if re.search(r"\.\W*$", t):
        # точку whisper ставит и на оборванной фразе; верить ей, кроме «э.», «и.», «что.»
        return filler or last in STRONG_UNFINISHED
    return filler or last in set(words)


# слова, после которых мысль не кончается, даже если whisper поставил точку
STRONG_UNFINISHED = {"и", "а", "но", "или", "что", "чтобы", "потому", "если", "когда",
                     "который", "которая", "которое", "которые", "в", "на", "с", "к", "по",
                     "за", "из", "у", "о", "от", "до", "для", "при", "про", "через",
                     "and", "or", "but", "the", "to", "of"}


def _stop_match(norm: str, stoplist: List[str]) -> bool:
    for s in stoplist:
        s = s.strip()
        if s.endswith("*"):
            p = normalize(s[:-1])
            if p and (norm == p or norm.startswith(p + " ")):
                return True
        elif norm == normalize(s):
            return True
    return False


def _collapse_loops(tokens: List[str], word_min: int, phrase_min: int) -> Tuple[List[str], int]:
    """Схлопнуть повторы подряд: слово ≥ word_min раз, фраза 2–4 слова ≥ phrase_min раз.
    Возвращает (токены, сколько токенов было в повторах)."""
    out: List[str] = []
    looped = 0
    i = 0
    low = [t.lower() for t in tokens]
    while i < len(tokens):
        best = None
        for n in (1, 2, 3, 4):
            need = word_min if n == 1 else phrase_min
            if i + n * need > len(tokens):
                continue
            unit = low[i:i + n]
            k = 1
            while low[i + k * n:i + (k + 1) * n] == unit:
                k += 1
            if k >= need and (best is None or k * n > best[0] * best[1]):
                best = (k, n)
        if best:
            k, n = best
            out.extend(tokens[i:i + n])
            looped += k * n
            i += k * n
        else:
            out.append(tokens[i])
            i += 1
    return out, looped


def clean(segments: List[dict], cfg: Dict, words: Optional[List[str]] = None
          ) -> Tuple[str, bool, str]:
    """Распознанные сегменты → (текст, неуверенно, причина отбраса). Пустой текст значит
    «ничего не показывать и не отправлять», причина — для журнала (без слов)."""
    kept: List[str] = []
    doubts: List[bool] = []
    unsure = False
    reasons: List[str] = []
    for s in segments or []:
        if not isinstance(s, dict):
            continue
        text = re.sub(r"\s+", " ", str(s.get("text", ""))).strip()
        if not re.search(r"[^\W\d_]", text):
            continue
        lp = float(s.get("avg_logprob", 0.0) or 0.0)
        nsp = float(s.get("no_speech_prob", 0.0) or 0.0)
        cr = float(s.get("compression_ratio", 1.0) or 1.0)
        if cr > cfg["compression_ratio_threshold"]:
            reasons.append("зацикливание (compression_ratio)")
            continue
        if lp < cfg["logprob_threshold"]:
            reasons.append("низкая уверенность")
            continue
        if nsp > cfg["no_speech_threshold"] and lp < cfg["uncertain_logprob"]:
            reasons.append("похоже на не-речь")
            continue
        # шаблоны галлюцинаций («Продолжение следует…», титры) — вырезать по предложениям;
        # одиночные слова стоп-листа («спасибо», «угу») — только если это вся реплика
        multi = [x for x in cfg["stoplist"] if x.endswith("*") or len(normalize(x).split()) > 1]
        sentences = [x for x in re.split(r"(?<=[.!?…])\s+", text) if x.strip()]
        left = [x for x in sentences if not _stop_match(normalize(x), multi)]
        if not left:
            reasons.append("стоп-лист")
            continue
        text = " ".join(left)
        toks = text.split()
        if len(toks) >= cfg["loop_min_words"]:
            collapsed, looped = _collapse_loops(toks, cfg["loop_repeats_word"],
                                                cfg["loop_repeats_phrase"])
        else:
            collapsed, looped = toks, 0
        if looped and looped * 2 >= len(toks):
            reasons.append("зацикливание (повторы)")
            continue
        text = " ".join(collapsed)
        doubt = lp < cfg["uncertain_logprob"] or nsp > cfg["uncertain_no_speech"]
        if doubt:
            unsure = True
        kept.append(text)
        doubts.append(doubt)
    text = re.sub(r"\s+", " ", " ".join(kept)).strip()
    if not text:
        return "", False, (reasons[0] if reasons else "пусто")
    norm = normalize(text)
    # одиночное «Спасибо», «Угу», «Пока» — самые частые выдумки whisper на шуме, но и
    # частые настоящие ответы: уверенно сказанное пропускаем, сомнительное — нет
    if _stop_match(norm, cfg["stoplist"]) and any(doubts):
        return "", False, "стоп-лист"
    # whisper повторил подсказку: в тексте только имена из словаря
    if words:
        vocab = set()
        for w in words:
            vocab.update(normalize(w).split())
        toks = norm.split()
        if len(toks) >= 2 and all(t in vocab for t in toks):
            return "", False, "повтор подсказки (только словарь)"
    return text, unsure, ""


# ---------------------------------------------------------------------------- конец реплики
IDLE, SPEECH, PAUSE = "idle", "speech", "pause"


class Endpointer:
    """Кадр за кадром решает, где реплика. feed() возвращает список действий:
        ("start",)                 — началась речь (для индикатора и для её голоса: ждать);
        ("check", n_samples)       — пауза ≥ end_pause_s: распознать первые n отсчётов
                                     и сказать verdict(текст);
        ("final", n_samples)       — реплика кончилась: распознать и отправить;
        ("drop", причина)          — реплика выброшена без распознавания;
        ("idle",)                  — снова тишина (после final/drop);
        ("released",)              — «подожди» снято само (отправка, её голос);
        ("hold_expired",)          — «подожди» держалось дольше hold_max_s.
    Звук копится в self.audio (байты s16le) — только в памяти."""

    def __init__(self, cfg: Dict):
        self.cfg = cfg
        n_pre = max(1, int(round(cfg["preroll_s"] / FRAME_S)))
        self.ring: deque = deque(maxlen=n_pre)
        self.state = IDLE
        self.audio = bytearray()
        self.frames = 0              # кадров в реплике
        self.speech_frames = 0
        self.speech_db: List[float] = []
        self.silence = 0             # кадров тишины подряд
        self.run = 0                 # кадров речи подряд (для начала)
        self.last_speech_end = 0     # сколько отсчётов было на конец последней речи
        self.checked = False         # для этой паузы уже спрашивали verdict
        self.waiting_more = False    # verdict: «оборвано» — ждём до max_pause
        self.held = False
        self.hold_frames = 0
        self.muted = False

    # --- управление
    def mute(self) -> List[tuple]:
        """Её голос: кадры больше не слушать. Если он как раз начал говорить (её голос
        пропустили за миг до его первых слов) — то, что он успел сказать, не выбрасывать,
        а отправить."""
        acts = self._finish() if self.state != IDLE else self._release()
        self.muted = True
        self.ring.clear()
        return acts

    def unmute(self) -> None:
        self.muted = False
        self.ring.clear()
        self.run = 0

    def hold(self, on: bool) -> List[tuple]:
        self.held = on
        self.hold_frames = 0
        if not on and self.state == PAUSE and self.silence * FRAME_S >= self.cfg["end_pause_s"]:
            return self._finish()
        return []

    def send_now(self) -> List[tuple]:
        if self.state == IDLE:
            return self._release()
        return self._finish()

    def _release(self) -> List[tuple]:
        if not self.held:
            return []
        self.held = False
        return [("released",)]

    # --- кадры
    def feed(self, pcm: bytes, prob: float, db: float) -> List[tuple]:
        if self.muted:
            return []
        cfg = self.cfg
        acts: List[tuple] = []
        if self.held:
            # «подожди» не вечное: забытое не должно держать следующую реплику минутами
            self.hold_frames += 1
            if self.hold_frames * FRAME_S >= cfg["hold_max_s"]:
                self.held = False
                acts.append(("hold_expired",))
        if self.state == IDLE:
            self.ring.append(pcm)
            self.run = self.run + 1 if prob >= cfg["vad_start"] else 0
            if self.run >= cfg["start_frames"]:
                self.state = SPEECH
                self.audio = bytearray(b"".join(self.ring))
                self.frames = len(self.ring)
                self.ring.clear()
                self.speech_frames = self.run
                self.speech_db = [db]
                self.silence = 0
                self.last_speech_end = len(self.audio)
                self.checked = False
                self.waiting_more = False
                return acts + [("start",)]
            return acts

        self.audio += pcm
        self.frames += 1
        if self.state == SPEECH:
            if prob >= cfg["vad_continue"]:
                self.speech_frames += 1
                self.speech_db.append(db)
                self.last_speech_end = len(self.audio)
            else:
                self.state = PAUSE
                self.silence = 1
                self.run = 0
        else:                                   # PAUSE: вернуться в речь — как начать её:
            self.run = self.run + 1 if prob >= cfg["vad_start"] else 0   # несколько кадров
            if self.run >= cfg["start_frames"]:          # подряд, а не один всплеск (лай)
                self.state = SPEECH
                self.speech_frames += self.run
                self.speech_db.append(db)
                self.silence = 0
                self.run = 0
                self.checked = False
                self.waiting_more = False
                self.last_speech_end = len(self.audio)
            else:
                self.silence += 1

        if self.frames * FRAME_S >= cfg["max_utterance_s"]:
            return acts + self._finish()
        if self.held:
            return acts
        if self.state != PAUSE:
            return acts
        pause = self.silence * FRAME_S
        if self.waiting_more:
            if pause >= cfg["max_pause_s"]:
                return acts + self._finish()
            return acts
        if pause >= cfg["end_pause_s"] and not self.checked:
            if self.speech_frames * FRAME_S < cfg["min_speech_s"]:
                return acts + self._reset_utterance("короткий звук")
            self.checked = True
            return acts + [("check", self._cut())]
        return acts

    def verdict(self, text: str) -> List[tuple]:
        """Ответ на ("check", n): текст первых n отсчётов. Оборвано — ждать до max_pause;
        иначе — реплика кончилась."""
        if self.state == IDLE:
            return []
        if self.state == SPEECH:
            return []                # пока распознавали, он снова заговорил — ждём дальше
        if self.held:
            return []
        if text and unfinished(text, self.cfg["unfinished_words"]):
            if self.silence * FRAME_S >= self.cfg["max_pause_s"]:
                return self._finish()
            self.waiting_more = True
            return [("waiting_more",)]
        return self._finish()

    # --- внутреннее
    def _cut(self) -> int:
        """Сколько отсчётов отдать в распознавание: до конца речи + немного тишины."""
        keep = int(self.cfg["tail_keep_s"] * RATE) * 2
        return min(len(self.audio), self.last_speech_end + keep) // 2

    def _finish(self) -> List[tuple]:
        if self.speech_frames * FRAME_S < self.cfg["min_speech_s"]:
            return self._reset_utterance("короткий звук")
        if self.speech_db:
            loud = sorted(self.speech_db)[len(self.speech_db) // 2]
            if loud < self.cfg["min_speech_dbfs"]:
                return self._reset_utterance("тихо — далеко или фон")
        n = self._cut()
        acts: List[tuple] = [("final", n)] + self._release()
        self.state = IDLE
        self.waiting_more = False
        self.checked = False
        self.ring.clear()
        self.run = 0
        acts.append(("idle",))
        return acts

    def _reset_utterance(self, why: str) -> List[tuple]:
        self.state = IDLE
        self.audio = bytearray()
        self.frames = self.speech_frames = self.silence = self.run = 0
        self.speech_db = []
        self.checked = self.waiting_more = False
        return [("drop", why)] + self._release() + [("idle",)]

    def take(self, n_samples: int) -> bytes:
        """Забрать звук реплики (после final) и забыть его."""
        data = bytes(self.audio[:n_samples * 2])
        self.audio = bytearray()
        self.frames = self.speech_frames = self.silence = 0
        self.speech_db = []
        return data
