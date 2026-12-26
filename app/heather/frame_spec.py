"""Отпечатки описаний. Этот файл загружается и в изолированном процессе guard.py."""
import hashlib
import json
import re

LABELS = {"scene": "сцена", "subject": "внешность", "pose": "поза", "clothing": "одежда",
          "style": "стиль", "model": "модель", "aspect": "пропорции", "seed": "зерно"}
_PART = re.compile(r"(?<!\S)(Scene|Subject|Pose|Clothing|Style):\s*", re.I)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def fingerprint(item):
    prompt = item.get("prompt")
    aspect, model, seed = item.get("aspect", "1:1"), item.get("model"), item.get("seed")
    result = dict(signature=digest([prompt, aspect, model, seed]), prompt=digest(prompt),
                  aspect=digest(aspect), model=digest(model) if model else "", seed=digest(seed))
    if not isinstance(prompt, str) or len(prompt) > 16384:
        return result
    parts = list(_PART.finditer(prompt))
    # Повтор одной секции или текст перед первой секцией делают сравнение ненадёжным.
    if not parts or parts[0].start() or len({m[1].lower() for m in parts}) != len(parts):
        return result
    result["order"] = digest([m[1].lower() for m in parts])
    for i, m in enumerate(parts):
        end = parts[i + 1].start() if i + 1 < len(parts) else len(prompt)
        key = m[1].lower()
        if not prompt[m.end():end].strip():
            continue
        result[key] = digest(prompt[m.start():end])
        if key == "subject":
            result["identity"] = digest(" ".join(prompt[m.end():end].casefold().split()))
    return result


def frames(args):
    images = args.get("images", [args])
    if isinstance(images, str):
        try:
            images = json.loads(images)
        except ValueError:
            return []
    if not isinstance(images, list) or not 1 <= len(images) <= 8 or not all(
            isinstance(i, dict) and "prompt" in i for i in images):
        return []
    scene = args.get("scene")
    if isinstance(scene, str) and scene.strip() and all(isinstance(i["prompt"], str) for i in images):
        images = [dict(i, prompt=scene.strip() + "\n" + i["prompt"]) for i in images]
    return [fingerprint(i) for i in images]


def changes(base, actual):
    if not base or not actual:
        return None
    if base["prompt"] != actual.get("prompt") and (
            not base.get("order") or base["order"] != actual.get("order")):
        return None
    return [k for k in LABELS if base.get(k) != actual.get(k)]
