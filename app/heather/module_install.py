"""Owner-side installation of trusted, externally developed modules. No daemon or model entry point."""
from __future__ import annotations

import asyncio
import logging
import os
import re
from pathlib import Path
import shutil
import stat
import tempfile
import time
import uuid

from . import config, modules

log = logging.getLogger("heather.module_install")


async def run_tests(path: Path, cmd: list[str],
                    timeout: float | None = None) -> tuple[bool, str]:
    """Прогон тестов модуля → (прошли, хвост вывода). По тайм-ауту группа процессов убивается,
    в ответе — что успело напечататься и сколько секунд шло."""
    timeout = config.MODULE_TEST_TIMEOUT if timeout is None else timeout
    env = dict(os.environ)
    for k in config.SECRET_ENV_KEYS:
        env.pop(k, None)
    env["HEATHER_SOCKET"] = "/nonexistent/heather-test.sock"   # тесты не должны трогать демона
    t0 = time.monotonic()
    try:
        proc = await asyncio.create_subprocess_exec(
            "nice", "-n", "15", *cmd, cwd=str(path), env=env,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            start_new_session=True)
    except OSError as e:
        return False, f"не запустились: {e}"
    buf = bytearray()

    async def pump() -> None:
        assert proc.stdout
        while chunk := await proc.stdout.read(65536):
            buf.extend(chunk)
            del buf[:-65536]                # держим только хвост

    reader = asyncio.ensure_future(pump())

    async def finish() -> None:
        await asyncio.shield(reader)        # тайм-аут не отменяет чтение: хвост ещё нужен
        await proc.wait()

    try:
        await asyncio.wait_for(finish(), timeout)
    except asyncio.TimeoutError:
        try:
            os.killpg(proc.pid, 9)
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(reader, 5)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            reader.cancel()
        try:
            await asyncio.wait_for(proc.wait(), 5)
        except asyncio.TimeoutError:
            pass
        took = time.monotonic() - t0
        tail = buf.decode("utf-8", "replace")[-3000:]
        msg = (f"тесты не уложились в {int(timeout)} с: остановлены через {int(took)} с, "
               f"им нужно больше {int(timeout)} с (до остановки они успели напечатать то, что выше)")
        log.warning("тесты %s: %s", path.name, msg)
        return False, (tail + "\n\n" if tail.strip() else "") + msg
    took = time.monotonic() - t0
    text = buf.decode("utf-8", "replace")[-4000:]
    log.info("тесты %s: код %s за %.0f с", path.name, proc.returncode, took)
    return proc.returncode == 0, text + f"\n(тесты шли {int(took)} с)"


_SKIP_NAMES = (".git", "__pycache__", "*.pyc", ".pytest_cache")


def _special(p: Path) -> bool:
    """Сокет, канал, устройство — то, что copytree скопировать не может ([Errno 6] на mpv.sock)."""
    try:
        mode = os.lstat(p).st_mode
    except OSError:
        return True
    return not (stat.S_ISREG(mode) or stat.S_ISDIR(mode) or stat.S_ISLNK(mode))


def _ignore(top: Path | None = None, skip_state: bool = False):
    """ignore для copytree: кэш, особые файлы и (если skip_state) верхняя state/."""
    by_name = shutil.ignore_patterns(*_SKIP_NAMES)

    def ignore(d: str, names: list[str]) -> set[str]:
        out = set(by_name(d, names))
        if skip_state and top is not None and Path(d) == top and "state" in names:
            out.add("state")
        out.update(n for n in names if n not in out and _special(Path(d) / n))
        return out
    return ignore


def test_copy(src: Path, work: Path) -> None:
    """Test against a private copy with an empty state directory."""
    shutil.copytree(src, work, symlinks=True, ignore=_ignore(src, skip_state=True))
    (work / "state").mkdir(mode=0o700, exist_ok=True)


def install(name: str, src: Path, *, publish=None, previous_dir=None) -> Path:
    """Preserve the running module's state, rolling back on registry publication failure."""
    if not modules.NAME_RE.fullmatch(name):
        raise ValueError("некорректное имя модуля")
    dst = config.MODULES / name
    if dst.is_symlink() or (dst.exists() and not dst.is_dir()):
        raise ValueError("каталог модуля должен быть обычной папкой")
    if src.resolve() == dst.resolve():
        if publish:
            publish()
        return dst
    if config.MODULES.resolve().is_relative_to(src.resolve()):
        raise ValueError("папка исходников содержит каталог установки")
    config.MODULES.mkdir(parents=True, exist_ok=True)
    old = None
    with tempfile.TemporaryDirectory(dir=config.MODULES, prefix=f".{name}-") as tmp:
        new = Path(tmp) / "new"
        has_state = (dst / "state").is_dir() and not (dst / "state").is_symlink()
        shutil.copytree(src, new, symlinks=True, ignore=_ignore(src, skip_state=has_state))
        if dst.exists():
            stamp = time.strftime("%Y%m%d-%H%M%S")
            old = config.MODULES / ".old" / f"{name}-{stamp}-{uuid.uuid4().hex[:8]}"
            old.parent.mkdir(parents=True, exist_ok=True)
            dst.rename(old)
        moved = swapped = False
        try:
            if has_state:
                (old / "state").rename(new / "state")
                moved = True
            new.rename(dst)
            swapped = True
            if previous_dir and old:
                previous_dir(old)
            if publish:
                publish()
        except BaseException:
            if swapped:
                dst.rename(new)
            if moved:
                (new / "state").rename(old / "state")
            if old:
                old.rename(dst)
            raise
    if has_state:
        try:
            shutil.copytree(dst / "state", old / "state", symlinks=True, ignore=_ignore())
        except (OSError, shutil.Error) as e:
            log.warning("копия state/ в %s неполная: %s", old, e)
    return dst


async def connect(source: Path) -> Path:
    if os.environ.get("HEATHER_ROLE") or os.environ.get("HEATHER_MODULE") or config.DEV:
        raise ValueError("подключение доступно только извне рабочего экземпляра")
    source = source.resolve(strict=True)
    manifest = modules.read_manifest(source)
    name = manifest.get("name")
    if not isinstance(name, str) or not modules.NAME_RE.fullmatch(name):
        raise ValueError("name должен содержать от 2 до 41 буквы, цифры или дефиса и начинаться с буквы")
    errors = modules.validate_manifest(manifest, name, modules.ALL_PERMS)
    if errors:
        raise ValueError(", ".join(errors))
    if config.MODULES.resolve().is_relative_to(source):
        raise ValueError("укажи папку одного модуля")
    with tempfile.TemporaryDirectory(prefix="heather-module-") as tmp:
        # Install the same snapshot that went into testing, without test artifacts.
        snapshot = Path(tmp) / ".source"
        if snapshot.is_relative_to(source):
            raise ValueError("папка модуля содержит временный каталог")
        shutil.copytree(source, snapshot, symlinks=True, ignore=_ignore(source, skip_state=True))
        if modules.read_manifest(snapshot) != manifest:
            raise ValueError("Манифест изменился. Повтори установку.")
        check = Path(tmp) / name
        test_copy(snapshot, check)
        for field in ("sensor", "tools"):
            if manifest.get(field) and (issue := modules.preflight(check, manifest[field])):
                raise ValueError(f"Не запускается {field} — {issue}")
        ok, output = await run_tests(check, manifest["test"])
        if not ok:
            raise ValueError(f"Тесты модуля не прошли. {output}")
        with modules.registry() as state:
            previous = state.get(name, {})
            state[name] = {**previous, "enabled": previous.get("enabled", True),
                           "approved": sorted(set(manifest["permissions"])),
                           "title": manifest.get("title") or name, "installed": time.time(),
                           "version": manifest.get("version", "")}
            state[name].pop("recovery", None)
            dst = config.MODULES / name
            # In-place registration leaves the developer's own checkout untouched.
            if source == dst.resolve():
                if modules.read_manifest(source) != manifest or dst.is_symlink():
                    raise ValueError("изменился каталог модуля")
                modules.save_state(state)
                return dst
            (snapshot / "state").mkdir(mode=0o700)

            def recovery(old):
                if manifest.get("sensor") and previous.get("enabled"):
                    state[name]["recovery"] = {"folder": old.name, "inode": dst.stat().st_ino,
                                               "version": previous.get("version")}

            return install(name, snapshot, publish=lambda: modules.save_state(state), previous_dir=recovery)


def recover_sensor(name, inode):
    """Один откат к предшественнику только в первый час после внешнего обновления."""
    if not modules.NAME_RE.fullmatch(name) or config.DEV:
        return False
    with modules.registry() as state:
        current = state.get(name, {})
        recovery = current.get("recovery") or {}
        folder = recovery.get("folder", "")
        if (not current.get("enabled") or recovery.get("inode") != inode
                or not 0 <= time.time() - current.get("installed", 0) < 3600
                or not re.fullmatch(name + r"-[0-9]{8}-[0-9]{6}-[0-9a-f]{8}", folder)):
            return False
        old = config.MODULES / ".old" / folder
        live = config.MODULES / name
        if old.is_symlink() or old.parent.is_symlink() or live.stat().st_ino != inode:
            return False
        manifest = modules.read_manifest(old)
        if (manifest.get("version") != recovery.get("version") or not manifest.get("sensor")
                or modules.validate_manifest(manifest, name, set(current.get("approved", [])))
                or modules.preflight(old, manifest["sensor"])):
            return False
        current.pop("recovery", None)
        current.update(version=manifest["version"], title=manifest.get("title") or name,
                       installed=time.time(), restored=True)
        install(name, old, publish=lambda: modules.save_state(state))
        return True
