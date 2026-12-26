"""Картинки посреди текста: метка [img:<путь>] или [img:<путь>|<подпись>] в её сообщении.

Перед записью проверяем метки, кадры из tmp/gen закрепляем в media вместе с сообщением.
Окну (и телефону) уходит разбор: части сообщения по
порядку — текст и картинки. Путь проверяет только этот файл, окно ничего не решает:
  * относительный — от её папки heather/, абсолютный — как есть;
  * после раскрытия ссылок файл лежит в разрешённом корне: heather/media/ или heather/tmp/gen/
    (остальная tmp/, «..», ссылки наружу, URL и file:// — нет);
  * обычный файл до 20 МиБ, расширение png/jpg/jpeg/webp/gif, и заголовок файла — правда
    картинка того же рода.
Плашка «картинка недоступна» остаётся для утраченных файлов из истории.
Метки внутри блоков кода (```) и `в обратных кавычках` не трогаются.
"""

from __future__ import annotations

import logging
import os
import re
import stat
from itertools import islice
from pathlib import Path

from . import config, media

log = logging.getLogger(__name__)

MAX_BYTES = 20 * 1024 * 1024        # столько же принимает image-gen
MAX_MARKS = 20                      # максимум проверок файлов на сообщение
EXTS = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
        ".webp": "image/webp", ".gif": "image/gif"}

# путь — без ] | и переводов строки; подпись — без ] и переводов строки
MARK_RE = re.compile(r"\[img:([^\]\|\n]{1,500})(?:\|([^\]\n]{0,300}))?\]", re.IGNORECASE)
_FENCE_RE = re.compile(r"^\s*```")
# незакрытая метка в конце текста (ответ ещё пишется) — для озвучки и окна потока
PARTIAL_RE = re.compile(r"\[img:[^\]\n]*$", re.IGNORECASE)


def roots() -> tuple[Path, ...]:
    return (config.MEDIA, config.HOME / "tmp" / "gen")


def sniff(head: bytes) -> str | None:
    """Род картинки по первым байтам файла."""
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    return None


def _local_path(ref: str) -> Path | None:
    ref = (ref or "").strip()
    if not ref or "\x00" in ref or "://" in ref or ref.lower().startswith("file:") or "\\" in ref:
        return None
    p = Path(ref)
    return None if ".." in p.parts or ref.startswith("~") else p


def resolve(ref: str) -> tuple[Path, str] | None:
    """Путь из метки → (настоящий путь, mime) или None, если отдавать нельзя."""
    p = _local_path(ref)
    if p is None:
        return None
    if not p.is_absolute():
        p = config.HOME / p
    try:
        real = p.resolve(strict=True)                     # ссылки раскрыты: наружу не уйти
    except (OSError, RuntimeError):
        return None
    for root in roots():
        try:
            # Подмена целого tmp/gen или media ссылкой не расширяет границы доступа.
            expected = config.HOME.resolve() / root.relative_to(config.HOME)
            if root.resolve() != expected:
                continue
            real.relative_to(expected)
            break
        except (ValueError, OSError, RuntimeError):
            continue
    else:
        return None
    mime = EXTS.get(real.suffix.lower())
    if mime is None:
        return None
    try:
        fd = os.open(real, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size == 0 or st.st_size > MAX_BYTES:
            return None
        head = os.read(fd, 16)
    except OSError:
        return None
    finally:
        os.close(fd)
    real_mime = sniff(head)
    if real_mime is None or real_mime != mime:
        return None
    return real, mime


def _code_lines(text: str) -> set[int]:
    """Номера строк внутри блоков ``` (вместе с самими строками ```)."""
    out, inside = set(), False
    for i, line in enumerate(text.split("\n")):
        if _FENCE_RE.match(line):
            out.add(i)
            inside = not inside
        elif inside:
            out.add(i)
    return out


def _marks(text: str):
    if not text or "[img:" not in text.lower():
        return
    code = _code_lines(text)
    line = pos = ticks = 0
    for m in MARK_RE.finditer(text):
        extra = text.count("\n", pos, m.start())
        if extra:
            line += extra
            ticks = 0
            pos = text.rfind("\n", pos, m.start()) + 1
        ticks += text.count("`", pos, m.start())
        pos = m.end()
        if line not in code and ticks % 2 == 0:
            yield m


def marks(text: str) -> list[re.Match]:
    """Настоящие метки (не в коде), по порядку, не больше MAX_MARKS."""
    return list(islice(_marks(text), MAX_MARKS))


def linked_text(text: str, attachments: list[dict]) -> str:
    """Привязки восстановленных файлов хранятся во вложениях. Правка исходной
    реплики в messages сбросила бы её записи памяти. Убираем только известные
    черновики, а для действительно утраченных кадров по-прежнему показываем плашку."""
    refs = {}
    for att in attachments:
        if not isinstance(att, dict) or not att.get("inline_only"):
            continue
        ref = att.get("inline_ref")
        if not isinstance(ref, str) or not isinstance(att.get("path"), str):
            continue
        try:
            rel = Path(att["path"]).relative_to(config.MEDIA)
        except ValueError:
            continue
        if ".." in rel.parts or any(c in str(rel) for c in "]|\n\\"):
            continue
        refs[ref] = f"media/{rel}"
        for draft in att.get("inline_drafts") or ():
            if isinstance(draft, str):
                refs[draft] = None
    return _replace_refs(text, refs)


def correct_paths(text: str, generated: set[str]) -> str:
    """Модель могла ошибиться в каталоге. Имя целиком должно быть в результате
    генератора этого хода. Путь с диска и произвольные ссылки не угадываем."""
    if not generated:
        return text
    refs = {}
    for m in marks(text):
        ref = m[1].strip()
        p = _local_path(ref)
        if p is None or p.name not in generated:
            continue
        if ref == p.name or p.parts[-4:-1] == ("heather", "tmp", "gen"):
            refs[m[1]] = f"tmp/gen/{p.name}"
    return _replace_refs(text, refs)


def _replace_refs(text: str, refs: dict[str, str | None]) -> str:
    if not refs:
        return text
    out, pos = [], 0
    for m in marks(text):
        if m[1] not in refs:
            continue
        out.append(text[pos:m.start()])
        if ref := refs[m[1]]:
            out.append(f"[img:{ref}" + text[m.end(1):m.end()])
        pos = m.end()
    return "".join(out) + text[pos:]


def _save_image(src: Path, mime: str, attachments: list[dict]) -> Path:
    if src.is_relative_to(config.MEDIA.resolve()):
        return src
    att = media.copy_private(src, max_bytes=MAX_BYTES)
    dst = Path(att["path"])
    if resolve(str(dst)) != (dst, mime):
        dst.unlink(missing_ok=True)
        raise media.MediaError("Копия картинки не прошла проверку.")
    attachments.append(dict(att, inline_only=True))
    return dst


def prepare(text: str, attachments=None, *, series=()) -> tuple[str, list[dict]]:
    """Проверить финал целиком, включая черновые абзацы до вызова инструмента."""
    atts = [dict(a) for a in attachments or ()]
    # send_file мог уже скопировать тот же исходник. Временное поле не уходит в БД.
    copies = {}
    for a in atts:
        src = a.pop("_inline_source", None)
        if src and (dest := resolve(a["path"])):
            copies[Path(src)] = dest[0]
    # Дополняем только известные результаты текущей генерации. Существующие
    # подписи и порядок меток оставляем, send_file не дублируем.
    expected = {}
    if series:
        root = config.HOME.resolve() / "tmp" / "gen"
        expected = {root / name: f"tmp/gen/{name}" for name in series
                    if re.fullmatch(r"[0-9]{8}-[0-9]{6}-[a-f0-9]{4}\.(?:png|jpg|webp)", name)}
        mentioned = {img[0] for mark in marks(text) if (img := resolve(mark[1]))}
        missing = [f"[img:{ref}]" for path, ref in expected.items() if path not in mentioned and path not in copies]
        if missing:
            text = "\n".join([text.rstrip(), *missing]).lstrip("\n")
    visible = set(copies)
    out = []
    pos = skipped = shown = 0
    for i, m in enumerate(_marks(text)):
        out.append(text[pos:m.start()])
        pos = m.end()
        image = resolve(m[1]) if i < MAX_MARKS else None
        if not image:
            skipped += 1
            continue
        src, mime = image
        if src not in copies:
            try:
                copies[src] = _save_image(src, mime, atts)
            except (media.MediaError, OSError, ValueError, RuntimeError) as exc:
                # Даже при заполненном диске можно показать проверенный оригинал.
                log.warning("Не удалось сохранить картинку в media (%s)", type(exc).__name__)
                if not resolve(str(src)):
                    skipped += 1
                    continue
                copies[src] = src
        try:
            path = str(copies[src].relative_to(config.HOME.resolve()))
        except (ValueError, OSError, RuntimeError):
            skipped += 1
            continue
        if any(c in path for c in "]|\n\\") or len(path) > 500:
            skipped += 1
            continue
        out.append(f"[img:{path}" + text[m.end(1):m.end()])
        shown += 1
        visible.add(src)
    if not out:
        return text, atts
    out.append(text[pos:])
    result = "".join(out)
    if skipped:
        log.warning("Пропущено меток картинок: %d, показано: %d", skipped, shown)
        result = re.sub(r"\n{3,}", "\n\n", result).strip()
        if not shown and not any(str(a.get("mime", "")).startswith("image/") for a in atts):
            result = (result + "\n\nНе удалось прикрепить картинку.").strip()
    if expected and (n := len(visible.intersection(expected))) < len(expected):
        result = re.sub(r"^(?:вс[её] (?:кадры |картинки )?готов[оы]|серия готова|готово|сделано)[!.… ]*",
                        "", result.strip(), flags=re.I)
        result = (f"Из {len(expected)} готовых кадров удалось показать {n}.\n" + result).strip()
    return result, atts


def parts(text: str) -> list[dict] | None:
    """Текст → [{"text": …} | {"img": {"path", "mime", "caption"} | {"img": None, "caption"}}].
    Меток нет — None (окно рисует сообщение как раньше)."""
    ms = marks(text)
    if not ms:
        return None
    out: list[dict] = []
    pos = 0
    for m in ms:
        before = text[pos:m.start()]
        if before.strip():
            out.append({"text": before.strip("\n")})
        caption = (m.group(2) or "").strip()[:300]
        r = resolve(m.group(1))
        if r is None:
            out.append({"img": None, "caption": caption})
        else:
            out.append({"img": {"path": str(r[0]), "mime": r[1]}, "caption": caption})
        pos = m.end()
    rest = text[pos:]
    if rest.strip():
        out.append({"text": rest.strip("\n")})
    return out


def strip(text: str) -> str:
    """Для озвучки: метки (и недописанная в конце) вырезаются, пустые строки от них — тоже."""
    if not text or "[img:" not in text.lower():
        return text
    t = MARK_RE.sub("", text)
    t = PARTIAL_RE.sub("", t)
    return re.sub(r"\n{3,}", "\n\n", t)


def paths(text: str) -> set[str]:
    """Проверенные пути картинок из меток — чтобы не показывать те же файлы ещё и вложением."""
    return {p["img"]["path"] for p in parts(text) or [] if p.get("img")}


def preview(text: str) -> str:
    """Для пузыря на другом мониторе: метки → 🖼 (с подписью, если есть)."""
    if not text or "[img:" not in text.lower():
        return text
    t = MARK_RE.sub(lambda m: "🖼" + (f" {m.group(2).strip()}" if (m.group(2) or "").strip() else ""), text)
    return PARTIAL_RE.sub("", t)
