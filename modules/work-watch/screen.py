"""Редкий разбор текста на экране: снимок монитора (grim) → распознавание (tesseract) → ответ.

Правила:
  * не чаще раза в MIN_INTERVAL (30 минут) — жёсткий лимит, общий для всех процессов
    (время последнего снимка — в state/screen.json под flock);
  * не снимать и не распознавать, пока идёт запись экрана;
  * снимок живёт только в tmp/ модуля и удаляется сразу после распознавания;
    распознанный текст на диск не пишется; секреты в нём скрываются.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
from pathlib import Path

from core import STATE_DIR, TMP_DIR, mask_secrets

MIN_INTERVAL = 30 * 60
MAX_CHARS = 8000
STALE_SHOT_SEC = 5 * 60          # забытый снимок старше — удаляется при любой уборке
READ_GRACE_SEC = 3 * 60          # без tesseract снимок ждёт, пока его прочитают, не дольше
RECORDERS = {"wf-recorder", "wl-screenrec", "gpu-screen-recorder"}
MONITOR_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,32}$")


def is_recording(runtime_dir: str | None = None, proc: str = "/proc") -> bool:
    """Идёт ли запись экрана: pid-файл Super+R ($XDG_RUNTIME_DIR/screenrec.pid) или любой
    процесс-рекордер в /proc."""
    runtime_dir = runtime_dir or os.environ.get("XDG_RUNTIME_DIR") or "/tmp"
    try:
        pid = Path(runtime_dir, "screenrec.pid").read_text().split()[0]
        if pid.isdigit() and Path(proc, pid, "comm").read_text().strip() in RECORDERS:
            return True
    except (OSError, IndexError):
        pass
    try:
        entries = os.listdir(proc)
    except OSError:
        return False
    for e in entries:
        if not e.isdigit():
            continue
        try:
            if Path(proc, e, "comm").read_text().strip() in RECORDERS:
                return True
        except OSError:
            continue
    return False


def sweep_tmp(tmp_dir: Path = TMP_DIR, max_age: float = STALE_SHOT_SEC,
              now: float | None = None) -> int:
    """Удалить забытые снимки. Возвращает, сколько удалено."""
    now = time.time() if now is None else now
    n = 0
    try:
        files = list(Path(tmp_dir).glob("shot-*"))
    except OSError:
        return 0
    for f in files:
        try:
            if now - f.stat().st_mtime >= max_age:
                f.unlink()
                n += 1
        except OSError:
            pass
    return n


def clean_ocr(text: str) -> str:
    lines = [ln.rstrip() for ln in text.replace("\f", "\n").splitlines()]
    out: list[str] = []
    for ln in lines:
        if not ln.strip() and (not out or not out[-1].strip()):
            continue
        out.append(ln)
    return "\n".join(out).strip()


class ScreenReader:
    def __init__(self, tmp_dir: Path = TMP_DIR, limit_file: Path = STATE_DIR / "screen.json",
                 run=subprocess.run, which=shutil.which, clock=time.time,
                 recording=is_recording, min_interval: float = MIN_INTERVAL,
                 read_grace: float = READ_GRACE_SEC):
        self.tmp_dir = Path(tmp_dir)
        self.limit_file = Path(limit_file)
        self.run = run
        self.which = which
        self.clock = clock
        self.recording = recording
        self.min_interval = max(MIN_INTERVAL, min_interval)   # ниже 30 минут лимит не опустить
        self.read_grace = read_grace
        self._langs: str | None = None

    # --- лимит ---
    def _locked(self):
        self.limit_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        f = open(self.limit_file.with_name(self.limit_file.name + ".lock"), "a")
        fcntl.flock(f, fcntl.LOCK_EX)
        return f

    def _read_last(self) -> float | None:
        try:
            v = json.loads(self.limit_file.read_text("utf-8")).get("last")
            return float(v) if v is not None else None
        except (OSError, ValueError, TypeError, AttributeError):
            return None

    def _write_last(self, value: float | None) -> None:
        tmp = self.limit_file.with_name(self.limit_file.name + ".tmp")
        tmp.write_text(json.dumps({"last": value}), "utf-8")
        os.replace(tmp, self.limit_file)

    def wait_left(self) -> float:
        """Сколько секунд ещё нельзя снимать (0 — можно)."""
        last = self._read_last()
        if last is None:
            return 0.0
        now = self.clock()
        return max(0.0, min(last, now) + self.min_interval - now)

    def _reserve(self) -> tuple[bool, float | None, float]:
        """Под замком: проверить лимит и занять его. (можно?, прежнее значение, ждать сек)."""
        with self._locked():
            last = self._read_last()
            now = self.clock()
            if last is not None:
                if last > now:              # часы ушли назад — отсчёт заново от «сейчас»
                    last = now
                    self._write_last(now)
                left = last + self.min_interval - now
                if left > 0:
                    return False, last, left
            self._write_last(now)
            return True, last, 0.0

    def _rollback(self, prev: float | None) -> None:
        with self._locked():
            self._write_last(prev)

    # --- распознавание ---
    def _ocr_langs(self) -> str:
        if self._langs is None:
            langs = "eng"
            try:
                r = self.run(["tesseract", "--list-langs"], capture_output=True, text=True,
                             timeout=15)
                have = set((r.stdout or "").split())
                picked = [x for x in ("rus", "eng") if x in have]
                langs = "+".join(picked) or "eng"
            except (OSError, subprocess.SubprocessError):
                pass
            self._langs = langs
        return self._langs

    @staticmethod
    def _unlink(p: Path) -> None:
        try:
            p.unlink()
        except FileNotFoundError:
            pass

    def read(self, monitor: str) -> tuple[bool, str]:
        """(успех, текст для Хизер)."""
        sweep_tmp(self.tmp_dir, now=self.clock())
        if not monitor or not MONITOR_RE.match(monitor):
            return False, "Не знаю, какой монитор активный, — снимок не делаю."
        if self.recording():
            return False, "Идёт запись экрана — снимок не делаю."
        if not self.which("grim"):
            return False, "Нет grim — снимок сделать нечем."
        ok, prev, left = self._reserve()
        if not ok:
            return False, (f"Смотреть экран можно не чаще раза в {int(self.min_interval // 60)} "
                           f"минут. Следующий раз — через {max(1, int(left // 60 + 0.999))} мин.")
        self.tmp_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        shot = self.tmp_dir / f"shot-{secrets.token_hex(6)}.png"
        try:
            r = self.run(["nice", "-n", "19", "grim", "-l", "1", "-o", monitor, str(shot)],
                         capture_output=True, text=True, timeout=20)
            failed = r.returncode != 0 or not shot.exists()
            err = (r.stderr or "").strip()[:200]
        except (OSError, subprocess.SubprocessError) as e:
            failed, err = True, str(e)[:200]
        if failed:
            self._unlink(shot)
            self._rollback(prev)        # снимка не было — лимит не тратим
            return False, f"Снимок не получился: {err or 'grim не создал файл'}."

        keep = False
        try:
            if self.recording():        # запись началась, пока снимали
                return False, "Началась запись экрана — снимок удалён, не смотрю."
            os.chmod(shot, 0o600)
            if not self.which("tesseract"):
                keep = True
                timer = threading.Timer(self.read_grace, self._unlink, args=(shot,))
                timer.daemon = True
                timer.start()
                return True, (f"tesseract не установлен. Снимок монитора {monitor}: {shot}\n"
                              f"Прочитай его инструментом Read сразу — через "
                              f"{int(self.read_grace // 60)} мин файл будет удалён. "
                              f"Секреты на снимке не пересказывай.")
            env = dict(os.environ, OMP_THREAD_LIMIT="1")
            try:
                r = self.run(["nice", "-n", "19", "tesseract", str(shot), "stdout",
                              "-l", self._ocr_langs(), "--psm", "3"],
                             capture_output=True, text=True, timeout=120, env=env)
            except (OSError, subprocess.SubprocessError) as e:
                return False, f"Распознать не получилось: {str(e)[:200]}."
            if r.returncode != 0:
                return False, f"Распознать не получилось: {(r.stderr or '').strip()[:200]}."
            if self.recording():
                return False, "Началась запись экрана — результат отброшен."
            text = mask_secrets(clean_ocr(r.stdout or ""))
            if not text:
                return True, f"На мониторе {monitor} текста не распознано."
            cut = ""
            if len(text) > MAX_CHARS:
                text, cut = text[:MAX_CHARS], "\n… (дальше обрезано)"
            return True, (f"Текст с монитора {monitor} (распознан, возможны ошибки; "
                          f"похожее на секреты скрыто):\n{text}{cut}")
        finally:
            if not keep:
                self._unlink(shot)
