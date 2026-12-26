"""Команды панели плеера в окне чата — без Claude: `python3 tools.py --ui <op>`.

op: status, pause, resume, toggle, next, prev, like, dislike, volume=<0–80>, stop,
duck_level=<0–100> (1.8.0: громкость музыки на фоне голоса Хизер, % от выбранной).
Печатает одну строку JSON {"ok": bool, "error"?: str, ...состояние как в state/now.json}.

Всё идёт через те же функции, что и инструменты Хизер, с теми же проверками: next и prev не
включают музыку во время записи экрана и поверх того, что слушает хозяин; resume не продолжает
поверх; pause, like, dislike, volume и stop работают всегда. like и dislike — те же music_like и
music_dislike (с контекстом), только без заметок и меток.

Вызовы панели, которые что-то меняют, идут по одному (замок state/ui.lock); status только
читает и не ждёт. next и prev могут качать дорожку (yt-dlp,
до трёх минут), поэтому выполняются в отдельном фоновом процессе: ответ ждёт его не дольше
JOB_WAIT, а дальше приходит с "loading": true. Процесс держит замок state/ui-job.lock, пока
работает: второй next/prev в это время получает отказ «уже переключаю», а now.json показывает
loading. Чем кончилось — в now.json (load_error, если не вышло).

С 1.4.0: очередь пуста, а радио включено (запас не успел или подбор упал) — next не отказывает,
а в том же фоновом процессе подбирает дорожку по правилам радио и включает её (loading, пока
идёт подбор). Без радио пустая очередь — прежний отказ.

С 1.6.0: во время голосового разговора resume, toggle (продолжение), next и prev отказывают так
же, как инструменты Хизер без force; в ответе есть voice_paused и voice_ducked.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

MODULE_DIR = Path(__file__).resolve().parent
if str(MODULE_DIR) not in sys.path:          # фоновый процесс запускается с -I
    sys.path.insert(0, str(MODULE_DIR))

import player  # noqa: E402

OPS = ("status", "pause", "resume", "toggle", "next", "prev", "like", "dislike", "volume", "stop",
       "duck_level")
UI_LOCK_TIMEOUT = 3.0        # другой вызов панели (stop с затуханием и т. п.) — подождать
JOB_WAIT = 0.6               # next/prev: столько ждём фоновый процесс, потом "loading": true
UI_FADE = 0.15               # затухание при stop из панели (у Хизер 1,5 с — для панели долго)
VOLUME_RE = re.compile(r"^volume=(\d{1,3})$")
DUCK_RE = re.compile(r"^duck_level=(\d{1,3})$")      # 1.8.0


def parse(op: str) -> tuple[str, int | None]:
    """«pause» → ("pause", None); «volume=40» → ("volume", 40). Иначе ValueError с текстом."""
    op = str(op or "").strip().lower()
    m = VOLUME_RE.match(op)
    if m:
        v = int(m.group(1))
        if not 0 <= v <= player.MAX_VOLUME:
            raise ValueError(f"громкость — от 0 до {player.MAX_VOLUME}")
        return "volume", v
    if op == "volume" or op.startswith("volume="):
        raise ValueError(f"громкость — volume=<0–{player.MAX_VOLUME}>")
    m = DUCK_RE.match(op)
    if m:
        v = int(m.group(1))
        if not 0 <= v <= 100:
            raise ValueError("приглушение — от 0 до 100")
        return "duck_level", v
    if op == "duck_level" or op.startswith("duck_level="):
        raise ValueError("приглушение — duck_level=<0–100>")
    if op not in OPS:
        shown = {"volume": f"volume=<0–{player.MAX_VOLUME}>", "duck_level": "duck_level=<0–100>"}
        raise ValueError("неизвестная команда; есть: " + ", ".join(shown.get(o, o) for o in OPS))
    return op, None


def _flock_wait(fd: int, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.02)


def job_cmd(p: player.Player, op: str, lock_fd: int) -> list[str]:
    """Фоновый процесс для next/prev: тот же плеер (папки, сторож, контекст), что у вызова.
    lock_fd — номер унаследованного дескриптора замка ui-job.lock (процесс закроет его сам,
    перед последней записью now.json, чтобы там не осталось loading)."""
    cmd = [sys.executable, "-I", str(MODULE_DIR / "ui.py"), "job", op, "--lock-fd", str(lock_fd),
           "--state-dir", str(p.state_dir), "--music-dir", str(p.music_dir),
           "--mode-file", str(p.mode_file), "--voice-arg", p.voice_arg]
    if not p.desk_watch:
        cmd.append("--no-desk")
    if not p.spawn_watcher:
        cmd.append("--no-watcher")
    return cmd


def _switch(p: player.Player, op: str, wait: float) -> tuple[bool, str | None, bool]:
    """next/prev из панели. → (ok, ошибка, loading). Быстрые отказы — сразу; загрузка и запуск —
    в фоновом процессе, который держит замок ui-job.lock до конца."""
    p._dirs()
    fd = os.open(p.f_ui_job, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    try:
        if not _flock_wait(fd, 0.2):
            return False, "Уже переключаю дорожку — подожди пару секунд.", True
        st = p.load()
        if op == "next" and not st["queue"] and not st["radio"]:
            return False, "Очередь пуста — следующей нет.", False
        if op == "prev" and not p._prev_target()[0]:
            return False, "Возвращаться некуда: истории ещё нет.", False
        refusal = p.preflight(False)
        if refusal:
            p.log(f"ui {op} refused", refusal)
            return False, refusal, False
        try:
            # замок наследует фоновый процесс (pass_fds): он отпустится, когда тот завершится
            proc = subprocess.Popen(job_cmd(p, op, fd), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, pass_fds=(fd,), start_new_session=True,
                                    env=player.safe_env(), cwd=str(p.state_dir))
        except OSError as e:
            return False, f"не запустился фоновый процесс: {player.clean(e, 120)}", False
    finally:
        os.close(fd)
    try:
        proc.wait(timeout=wait)
    except subprocess.TimeoutExpired:
        proc.stdout.close()          # результат уже не ждём: он будет в now.json
        threading.Thread(target=proc.wait, daemon=True).start()     # пока мы живы — без зомби
        return True, None, True
    try:
        res = json.loads(proc.stdout.read(65536) or b"{}")
    except (OSError, ValueError):
        res = {}
    finally:
        proc.stdout.close()
    if not isinstance(res, dict) or "ok" not in res:
        return False, "фоновый процесс завершился без ответа", False
    return res["ok"] is True, (None if res["ok"] is True else player.clean(res.get("error"), 300)), False


def run(p: player.Player, op: str, wait: float = JOB_WAIT) -> dict:
    """Одна команда панели → ответ {"ok", "error"?, ...снимок}. Не бросает исключений."""
    loading = False
    try:
        name, arg = parse(op)
    except ValueError as e:
        name, ok, err = None, False, str(e)
    if name == "status":
        ok, err = True, None             # только чтение — без замка, чтобы не ждать чужой stop
    elif name:
        try:
            p._dirs()
            with player.FileLock(p.state_dir / "ui.lock", UI_LOCK_TIMEOUT):
                ok, err = True, None
                if p.load()["ui_error"]:
                    p.set_ui_error(None)          # новая команда — старая ошибка панели не нужна
                if name == "pause":
                    ok, err = p.pause()
                elif name == "resume":
                    ok, err = p.resume(False)
                elif name == "toggle":
                    state = p.paused()
                    if state is None and not p.alive():
                        # 1.10.0: ▶ в тишине — «включи музыку»: радио и сразу готовая дорожка
                        ok, err = p.autoplay(True)
                        if ok:
                            ok, err, loading = _switch(p, "next", wait)
                    elif state is None:
                        ok, err = False, "mpv не ответил."
                    else:
                        ok, err = p.resume(False) if state else p.pause()
                elif name in ("next", "prev"):
                    ok, err, loading = _switch(p, name, wait)
                elif name == "like":
                    ok, err = p.like(None, None)
                elif name == "dislike":
                    ok, err = p.dislike(None, None)
                elif name == "volume":
                    ok, err = p.volume(arg)
                elif name == "duck_level":
                    ok, err = p.set_duck_level(arg)
                elif name == "stop":
                    ok, err = p.stop()
        except (player.Busy, player.MusicError) as e:
            ok, err = False, str(e)
        except Exception as e:  # noqa: BLE001 — панель должна получить ответ
            p.log("ui error", f"{op}: {type(e).__name__}: {e}")
            ok, err = False, f"сбой в модуле: {type(e).__name__}: {player.clean(e, 200)}"
    out: dict = {"ok": bool(ok)}
    if not ok:
        out["error"] = player.clean(err, 300) or "не получилось"
    try:
        out.update(p.snapshot())
    except Exception as e:  # noqa: BLE001
        p.log("ui error", f"snapshot: {type(e).__name__}: {e}")
    if loading:
        out["loading"] = True
    return out


def _player(argv: list[str], **kw) -> tuple[player.Player, list[str]]:
    """Скрытые флаги (для тестов): --state-dir D, --music-dir D, --mode-file F, --voice-arg A,
    --no-desk, --no-watcher."""
    state_dir, music_dir = player.STATE_DIR, player.MUSIC_DIR
    mode_file, voice_arg = player.MODE_FILE, player.VOICE_ARG
    desk_watch, spawn_watcher, rest = True, True, []
    it = iter(argv)
    for a in it:
        if a == "--lock-fd":
            next(it, None)               # разбирает job_main
        elif a == "--state-dir":
            state_dir = Path(next(it, "") or player.STATE_DIR)
        elif a == "--music-dir":
            music_dir = Path(next(it, "") or player.MUSIC_DIR)
        elif a == "--mode-file":
            mode_file = Path(next(it, "") or player.MODE_FILE)
        elif a == "--voice-arg":
            voice_arg = next(it, "") or player.VOICE_ARG
        elif a == "--no-desk":
            desk_watch = False
        elif a == "--no-watcher":
            spawn_watcher = False
        else:
            rest.append(a)
    p = player.Player(state_dir=state_dir, music_dir=music_dir, desk_watch=desk_watch,
                      spawn_watcher=spawn_watcher, app_probe=None if desk_watch else (lambda: None),
                      mode_file=mode_file, voice_arg=voice_arg, **kw)
    return p, rest


def main(argv: list[str]) -> int:
    """tools.py --ui <op> [скрытые флаги] → одна строка JSON; код выхода 0 при ok, иначе 1."""
    try:
        p, rest = _player(argv, fade_seconds=UI_FADE)
    except player.MusicError as e:
        print(json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False))
        return 1
    out = run(p, rest[0] if len(rest) == 1 else "") if len(rest) <= 1 else \
        {"ok": False, "error": "одна команда за вызов"}
    print(json.dumps(out, ensure_ascii=False))
    return 0 if out.get("ok") else 1


def job_main(argv: list[str]) -> int:
    """Фоновый процесс next/prev (запускает _switch). Замок ui-job.lock унаследован от вызова и
    держится, пока процесс жив. Итог — строкой JSON в stdout (если вызов ещё ждёт) и в now.json."""
    lock_fd = None
    if "--lock-fd" in argv:
        try:
            lock_fd = int(argv[argv.index("--lock-fd") + 1])
        except (IndexError, ValueError):
            lock_fd = None
    p, rest = _player(argv, fade_seconds=UI_FADE)
    op = rest[0] if rest else ""
    try:
        if op == "next":
            ok, text = p.next(force=False)
        elif op == "prev":
            ok, text = p.prev(force=False)
        else:
            ok, text = False, "неизвестная фоновая команда"
    except (player.Busy, player.MusicError) as e:
        ok, text = False, str(e)
    except Exception as e:  # noqa: BLE001
        p.log("ui job error", f"{op}: {type(e).__name__}: {e}")
        ok, text = False, f"сбой в модуле: {type(e).__name__}"
    if not ok:
        # Пока держим замок, снимок уже содержит результат и ещё показывает загрузку.
        p.set_ui_error(f"{'Следующая' if op == 'next' else 'Назад'}: {player.clean(text, 260)}")
    if lock_fd is not None and lock_fd > 2:
        try:
            os.close(lock_fd)        # работа кончилась: в now.json больше не «loading»
        except OSError:
            pass
    p.publish()
    line = json.dumps({"ok": ok, "error": None if ok else player.clean(text, 300)}, ensure_ascii=False)
    try:
        os.write(1, (line + "\n").encode())
    except OSError:
        pass                         # вызов панели уже ответил "loading" и ушёл
    return 0


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "job":
        sys.exit(job_main(sys.argv[2:]))
    sys.exit(main(sys.argv[1:]))
