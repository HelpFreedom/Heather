"""Вложения: всё, что хозяин присылает (и что она присылает сама), копируется в media/ГГГГ-ММ/.

Через 60 дней (настройка media_keep_days) файлы удаляются; каждое удаление записывается в
media/cleanup.log (JSON-строки: когда, что, размер) — сообщение в ленте остаётся, а вместо
превью окно покажет «файл удалён».
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import mimetypes
import os
import re
import shutil
import subprocess
import stat
from contextlib import ExitStack
import time
import urllib.parse
from pathlib import Path

from . import config

log = logging.getLogger("heather.media")

MAX_FILE = 2 * 1024 ** 3          # 2 ГБ на файл — больше не копируем (папка не раздувается)


class MediaError(Exception):
    pass


def _safe_name(name: str) -> str:
    name = os.path.basename(name or "файл").strip() or "файл"
    name = re.sub(r"[\x00-\x1f/\\]+", "_", name)
    return name[-120:]


def _target(name: str) -> Path:
    d = config.MEDIA / time.strftime("%Y-%m")
    d.mkdir(parents=True, exist_ok=True)
    stem = time.strftime("%d_%H%M%S")
    p = d / f"{stem}_{_safe_name(name)}"
    i = 1
    while True:
        try:
            p.touch(mode=0o600, exist_ok=False)
            return p
        except FileExistsError:
            p = d / f"{stem}-{i}_{_safe_name(name)}"
            i += 1


def mime_of(path: Path, hint: str = "") -> str:
    if hint and "/" in hint and hint != "application/octet-stream":
        return hint
    guess = mimetypes.guess_type(path.name)[0]
    if guess:
        return guess
    try:
        out = subprocess.run(["file", "-b", "--mime-type", str(path)], capture_output=True,
                             text=True, timeout=5).stdout.strip()
        return out or "application/octet-stream"
    except (OSError, subprocess.TimeoutExpired):
        return "application/octet-stream"


def _att(path: Path, name: str, mime: str = "") -> dict:
    return {"path": str(path), "name": name, "mime": mime_of(path, mime),
            "size": path.stat().st_size}


def from_path(src: str | Path, name: str | None = None) -> dict:
    src = Path(src).expanduser()
    if not src.is_file():
        raise MediaError(f"нет такого файла: {src}")
    size = src.stat().st_size
    if size > MAX_FILE:
        raise MediaError(f"«{src.name}» больше 2 ГБ — такие я не копирую к себе.")
    try:
        src.resolve().relative_to(config.MEDIA.resolve())
        return _att(src, name or src.name)          # уже у неё в media/
    except ValueError:
        pass
    dst = _target(name or src.name)
    try:
        shutil.copyfile(src, dst)
    except OSError:
        dst.unlink(missing_ok=True)
        raise
    return _att(dst, name or src.name)


def from_assignment(path: Path) -> dict:
    return copy_private(path)


def copy_private(path: Path, *, max_bytes: int = MAX_FILE) -> dict:
    """Open each component relative to Heather's home and create the delivery copy exclusively."""
    try:
        rel = path.relative_to(config.HOME)
    except ValueError as exc:
        raise MediaError("Нужен файл в рабочей области Хизер или переданное вложение.") from exc
    if not rel.parts or ".." in rel.parts:
        raise MediaError("Некорректный путь вложения.")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    with ExitStack() as stack:
        def opendir(parent, name, create=False):
            if create:
                try:
                    os.mkdir(name, 0o700, dir_fd=parent)
                except FileExistsError:
                    pass
            fd = os.open(name, flags, dir_fd=parent)
            stack.callback(os.close, fd)
            return fd

        home = opendir(None, config.HOME)
        parent = home
        for part in rel.parts[:-1]:
            parent = opendir(parent, part)
        src = stack.enter_context(os.fdopen(os.open(rel.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                                                    dir_fd=parent), "rb"))
        info = os.fstat(src.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid()
                or info.st_size > min(max_bytes, MAX_FILE)):
            raise MediaError("Нужен обычный файл из рабочей области.")
        media_dir = opendir(home, "media", create=True)
        month = time.strftime("%Y-%m")
        dest = opendir(media_dir, month, create=True)
        name = f"{time.time_ns()}_{_safe_name(rel.name)}"
        out = os.open(name, os.O_WRONLY | os.O_EXCL | os.O_CREAT | os.O_NOFOLLOW, 0o600, dir_fd=dest)
        try:
            with os.fdopen(out, "wb") as target:
                remaining = info.st_size
                digest = hashlib.sha256()
                while remaining:
                    data = src.read(min(remaining, 1024 * 1024))
                    if not data:
                        raise MediaError("Файл изменился при чтении.")
                    target.write(data)
                    digest.update(data)
                    remaining -= len(data)
                if src.read(1) or info.st_mtime_ns != os.fstat(src.fileno()).st_mtime_ns:
                    raise MediaError("Файл изменился при чтении.")
                target.flush()
                os.fsync(target.fileno())
            os.fsync(dest)
        except BaseException:
            os.unlink(name, dir_fd=dest)
            raise
    return {"path": str(config.MEDIA / month / name), "name": rel.name, "size": info.st_size,
            "mime": mimetypes.guess_type(rel.name)[0] or "application/octet-stream", "sha256": digest.hexdigest()}


def from_uris(uris: list[str]) -> list[dict]:
    out = []
    for u in uris:
        if not u.startswith("file://"):
            continue
        path = urllib.parse.unquote(urllib.parse.urlparse(u).path)
        p = Path(path)
        if p.is_dir():
            raise MediaError(f"«{p.name}» — папка; пришли файлы из неё.")
        out.append(from_path(p))
    return out


def from_base64(name: str, mime: str, b64: str) -> dict:
    try:
        data = base64.b64decode(b64, validate=False)
    except (ValueError, TypeError):
        raise MediaError("не смогла прочитать вставленные данные")
    if len(data) > MAX_FILE:
        raise MediaError("слишком большой файл")
    if not name or name in ("image.png", "вставка") and mime.startswith("image/"):
        ext = mimetypes.guess_extension(mime) or ".bin"
        name = f"вставка{ext}"
    dst = _target(name)
    try:
        dst.write_bytes(data)
    except OSError:
        dst.unlink(missing_ok=True)
        raise
    return _att(dst, name, mime)


def describe(att: dict) -> str:
    """Как вложение видит она (в тексте сообщения)."""
    rel = os.path.relpath(att["path"], config.HOME)
    kind = (att.get("mime") or "").split("/")[0]
    how = {"image": "картинка — посмотри через Read",
           "video": "видео",
           "audio": "звук",
           "text": "текст — можно прочитать через Read"}.get(kind, "файл")
    if att.get("mime") == "application/pdf":
        how = "PDF — можно прочитать через Read"
    mb = att.get("size", 0) / 1048576
    size = f"{mb:.1f} МБ" if mb >= 0.1 else f"{att.get('size', 0) // 1024} КБ"
    return f"[вложение: {rel} — {att.get('name')}, {att.get('mime')}, {size}; {how}]"


def cleanup(keep_days: int) -> int:
    """Удалить файлы старше keep_days. Возвращает число удалённых."""
    limit = time.time() - keep_days * 86400
    logp = config.MEDIA / "cleanup.log"
    removed = 0
    with open(logp, "a", encoding="utf-8") as logf:
        for p in sorted(config.MEDIA.rglob("*")):
            if not p.is_file() or p.name == "cleanup.log":
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            if st.st_mtime < limit:
                try:
                    p.unlink()
                    removed += 1
                    logf.write(json.dumps({"ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                                           "file": str(p.relative_to(config.MEDIA)),
                                           "size": st.st_size}, ensure_ascii=False) + "\n")
                except OSError as e:
                    log.warning("не удалила %s: %s", p, e)
    for d in sorted(config.MEDIA.glob("*"), reverse=True):
        if d.is_dir() and not any(d.iterdir()):
            d.rmdir()
    if removed:
        log.info("чистка media: удалено %d файлов старше %d дней", removed, keep_days)
    return removed


def folder_size(path: Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.lstat(os.path.join(root, f)).st_size
            except OSError:
                pass
    return total
