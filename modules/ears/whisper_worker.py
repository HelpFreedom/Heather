"""Распознавание одной записи — отдельный процесс в окружении whisperx-pipe.

Запускается из ears.py так:
  nice -n 19 ~/.local/share/heather/speech/.venv/bin/python -I whisper_worker.py --audio x.wav ...

Почему отдельный процесс: модель живёт ровно столько, сколько идёт распознавание; процесс
завершился — видеопамять гарантированно свободна. Работает на Python 3.11 из venv
whisperx-pipe (там стоят whisperx, faster-whisper, ctranslate2, torch), поэтому синтаксис —
не новее 3.11, и никаких импортов из папки модуля.

Используется faster-whisper — движок, на котором построен whisperx (те же модели
Systran/faster-whisper-*). Выравнивание слов whisperx здесь не нужно: хватает грубой
разметки по фразам, а лишняя модель — лишняя видеопамять.

Ничего не пишет на диск и не ходит в сеть (модель передаётся путём к локальной копии,
HF_HUB_OFFLINE выставляет ears.py). Результат — одна JSON-строка в stdout.
"""

import argparse
import gc
import json
import sys
import wave

RATE = 16000


def load_wav(path):
    import numpy as np

    with wave.open(path, "rb") as w:
        if w.getsampwidth() != 2 or w.getnchannels() != 1 or w.getframerate() != RATE:
            raise ValueError("ожидается WAV 16 кГц, моно, 16 бит")
        data = w.readframes(w.getnframes())
    return np.frombuffer(data, dtype=np.int16).astype(np.float32) / 32768.0


def speech_seconds(audio, threshold):
    """Сколько секунд речи находит Silero VAD (без модели whisper, на процессоре)."""
    from faster_whisper.vad import VadOptions, get_speech_timestamps

    opts = VadOptions(threshold=threshold, min_speech_duration_ms=250,
                      min_silence_duration_ms=500, speech_pad_ms=200)
    chunks = get_speech_timestamps(audio, vad_options=opts, sampling_rate=RATE)
    return sum(c["end"] - c["start"] for c in chunks) / RATE


def transcribe(audio, model_path, device, compute, language, threshold, threads):
    from faster_whisper import WhisperModel

    model = WhisperModel(model_path, device=device, compute_type=compute,
                         cpu_threads=threads, num_workers=1, local_files_only=True)
    try:
        segments, info = model.transcribe(
            audio, language=language, task="transcribe", beam_size=5,
            vad_filter=True,
            vad_parameters={"threshold": threshold, "min_speech_duration_ms": 250,
                            "min_silence_duration_ms": 500, "speech_pad_ms": 200},
            condition_on_previous_text=False,     # не тянуть галлюцинацию из фразы в фразу
            no_speech_threshold=0.6, log_prob_threshold=-1.0,
            compression_ratio_threshold=2.4, temperature=[0.0, 0.2, 0.4])
        out = []
        for s in segments:                         # генератор: распознаётся здесь
            out.append({"start": round(float(s.start), 2), "end": round(float(s.end), 2),
                        "text": s.text, "avg_logprob": float(s.avg_logprob),
                        "no_speech_prob": float(s.no_speech_prob),
                        "compression_ratio": float(s.compression_ratio)})
        return {"language": info.language,
                "language_probability": round(float(info.language_probability or 0), 3),
                "duration": round(float(info.duration), 2),
                "duration_after_vad": round(float(info.duration_after_vad), 2),
                "segments": out}
    finally:
        del model
        gc.collect()


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--audio", required=True)
    ap.add_argument("--model", required=True)
    ap.add_argument("--model-name", default="")
    ap.add_argument("--device", default="cuda")
    ap.add_argument("--compute", default="int8_float16")
    ap.add_argument("--language", default="auto")
    ap.add_argument("--vad-threshold", type=float, default=0.5)
    ap.add_argument("--cpu-model", default="")
    ap.add_argument("--cpu-model-name", default="")
    ap.add_argument("--threads", type=int, default=4)
    a = ap.parse_args(argv)
    language = None if a.language in ("", "auto") else a.language

    res = {"ok": True, "model": a.model_name, "device": a.device, "compute": a.compute,
           "fallback": ""}
    try:
        audio = load_wav(a.audio)
        res["speech_seconds"] = round(speech_seconds(audio, a.vad_threshold), 2)
        if res["speech_seconds"] < 0.3:            # речи нет — модель даже не грузим
            res.update({"segments": [], "language": "", "language_probability": 0.0,
                        "duration": round(len(audio) / RATE, 2), "duration_after_vad": 0.0})
        else:
            try:
                res.update(transcribe(audio, a.model, a.device, a.compute, language,
                                      a.vad_threshold, a.threads))
            except Exception as e:                 # нет места в видеопамяти, CUDA и т. п.
                if a.device != "cuda" or not a.cpu_model:
                    raise
                res["fallback"] = "видеокарта не справилась (%s), распознала на процессоре" % (
                    type(e).__name__,)
                res.update({"model": a.cpu_model_name, "device": "cpu", "compute": "int8"})
                gc.collect()
                res.update(transcribe(audio, a.cpu_model, "cpu", "int8", language,
                                      a.vad_threshold, a.threads))
    except Exception as e:
        res = {"ok": False, "error": "%s: %s" % (type(e).__name__, str(e)[:300])}
    sys.stdout.write(json.dumps(res, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
