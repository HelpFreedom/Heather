"""Проверка только локальных результатов генератора, без загрузки моделей и сетевых запросов."""
from __future__ import annotations

import json
import math
from pathlib import Path
import re
import subprocess
import sys

from . import config, inline_img


def inspect(name, request=""):
    resolved = inline_img.resolve("tmp/gen/" + name)
    if not resolved:
        return "Файл недоступен"
    path = resolved[0]
    try:
        from PIL import Image, ImageStat
        with Image.open(path) as image:
            w, h = image.size
            if w * h > 40_000_000:
                return "Файл слишком большой для проверки"
            image.thumbnail((256, 256))
            rgb = image.convert("RGB")
            deviation = max(ImageStat.Stat(rgb).stddev)
            red, green, blue = ImageStat.Stat(rgb).mean
    except ImportError:
        return "Декодирование недоступно"
    except Exception:
        return "Не удалось прочитать картинку"
    checks = [f"{w}×{h}"]
    if deviation < 1:
        checks.append("почти однотонный кадр")
    meta = path.with_suffix(".json")
    prompt = ""
    try:
        if meta.is_file() and not meta.is_symlink() and meta.stat().st_size <= 65536:
            doc = json.loads(meta.read_text("utf8"))
            if doc.get("file") == name:
                prompt = str(doc.get("prompt") or "")
                if doc.get("aspect_sent") and (match := re.fullmatch(r"(\d{1,4}):(\d{1,4})", str(doc.get("aspect")))):
                    x, y = map(int, match.groups())
                    if x and y:
                        checks.append("пропорции совпали" if abs(w*y/(h*x)-1) <= 0.05 else "пропорции отличаются")
    except (OSError, ValueError, AttributeError):
        pass
    if re.search(r"черно-бел|чёрно-бел|monochrome|black and white", prompt or request, re.I):
        checks.append("проверь цвет" if max(red, green, blue)-min(red, green, blue) > 20 else "нейтральные тона")
    checks.append(similarity(path, prompt or request))
    return " · ".join(checks)


def similarity(path, prompt):
    model = config.STATE / "clip-local"
    if prompt and (model / "model.safetensors").is_file():
        try:
            # Путь фиксирован. Никаких имён программ из метаданных или аргументов модели.
            res = subprocess.run([sys.executable, "-I", str(Path(__file__).with_name("visual_clip.py"))],
                input=json.dumps([str(model), str(path), prompt[:2000]]), timeout=12, check=True,
                capture_output=True, text=True, env={"HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1",
                                                    "OMP_NUM_THREADS": "2", "TOKENIZERS_PARALLELISM": "false"})
            score = float(res.stdout)
            if math.isfinite(score) and -1 <= score <= 1:
                return f"сходство с описанием по локальной модели {score:.2f} из 1".replace(".", ",")
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    return "сюжет не проверен"
