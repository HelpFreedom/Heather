"""Датчик ad-calendar 1.1: раз в минуту смотрит календарь рекламы и учёт и шлёт Хизер
напоминания (утреннее «сегодня реклама», «пора удалить пост»). Раз в 30 минут — тихая
сверка учёта с календарём. Вся логика — в reminders.py; здесь только цикл.

События уходят демону через $HEATHER_SOCKET: одна JSON-строка на соединение, одна строка
ответа; соединение каждый раз новое, поэтому после сна или перезапуска демона
переподключаться не к чему. Событие считается отправленным, только когда демон ответил ok.
В stdout (журнал демона) — только служебные строки, без имён и денег.
"""

from __future__ import annotations

import fcntl
import os
import signal
import sys
import time
from pathlib import Path

from core import AdCalendar
from reminders import Reminders, SocketSender

STATE_DIR = Path(__file__).resolve().parent / "state"
STARTUP_DELAY = 10.0       # после запуска (загрузка, перезапуск демона)
TICK_OFFSET = 2.0          # такт — на 2-й секунде минуты, чтобы «12:00» было в 12:00
MAX_SLEEP = 60.0


def log(msg: str) -> None:
    print(f"ad-calendar: {msg}", flush=True)


def seconds_to_next_tick(now: float) -> float:
    d = 60.0 - (now % 60.0) + TICK_OFFSET
    if d > 60.0:
        d -= 60.0
    return min(MAX_SLEEP, max(1.0, d))


def acquire_lock(state_dir: Path):
    """Один датчик на state/: второй экземпляр ждёт, пока первый не закончится."""
    state_dir.mkdir(parents=True, exist_ok=True)
    fd = os.open(state_dir / "sensor.lock", os.O_RDWR | os.O_CREAT, 0o600)
    warned = False
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except BlockingIOError:
            if not warned:
                log("другой датчик уже работает — жду")
                warned = True
            time.sleep(60)


def main() -> int:
    stop = {"flag": False}

    def _term(*_):
        stop["flag"] = True
    signal.signal(signal.SIGTERM, _term)
    signal.signal(signal.SIGINT, _term)

    lock = acquire_lock(STATE_DIR)
    cal = AdCalendar(STATE_DIR)
    rem = Reminders(cal, sender=SocketSender(os.environ.get("HEATHER_SOCKET")), out=log)
    if not os.environ.get("HEATHER_SOCKET"):
        log("нет HEATHER_SOCKET — события отправлять некуда, только сверка")
    log("запущен")
    deadline = time.monotonic() + STARTUP_DELAY
    while not stop["flag"] and time.monotonic() < deadline:
        time.sleep(0.5)
    while not stop["flag"]:
        try:
            rem.tick()
        except Exception as e:  # noqa: BLE001 — датчик не падает из-за одного такта
            log(f"ошибка такта: {type(e).__name__}")
        # спим короткими кусками: SIGTERM отрабатывает сразу, а после сна компьютера
        # такт идёт не позже чем через минуту (monotonic не считает время сна)
        until = time.monotonic() + seconds_to_next_tick(time.time())
        while not stop["flag"] and time.monotonic() < until:
            time.sleep(min(1.0, max(0.0, until - time.monotonic())))
    os.close(lock)
    log("остановлен")
    return 0


if __name__ == "__main__":
    sys.exit(main())
