"""Заглушки для тестов: поддельные часы, плата, временная папка внутри модуля.

Ни сети, ни экрана, ни D-Bus тестам не нужно: настоящая команда gearcube не вызывается
никогда — вместо неё FakeBoard или поддельный скрипт во временной папке.
"""

from __future__ import annotations

import os
import stat
import sys
import tempfile
import textwrap
from pathlib import Path

from gear import Controller, Journal, Reply, Store, check_value, parse_reply

HERE = Path(__file__).resolve().parent


def temp_dir() -> tempfile.TemporaryDirectory:
    """Временная папка внутри модуля (модулю писать можно только к себе)."""
    return tempfile.TemporaryDirectory(dir=HERE, prefix=".test-")


class Clock:
    def __init__(self, t: float = 1_800_000_000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, sec: float) -> None:
        self.t += sec

    def wait(self, sec: float, cancel=None) -> None:
        if cancel is not None and cancel.is_set():
            return
        self.t += sec


class FakeBoard:
    """Вместо run_gearcube: помнит вызовы, крутится/стоит, может молчать."""

    def __init__(self, clock: Clock, run: int = 1, online: bool = True, events: list | None = None,
                 fail_starts: int = 0):
        self.clock = clock
        self.run = run
        self.online = online
        self.calls: list[tuple[str, float, float]] = []      # (подкоманда, таймаут, время)
        self.args: list = []                                 # значения rpm/pwr/dir по порядку
        self.events = events if events is not None else []
        self.fail_starts = fail_starts
        self.rpm, self.pwr, self.dir = 2.5, 200, 1
        self.nomega = False         # ESP на связи, Mega молчит
        self.ignore: set[str] = set()   # настройки, которые плата «не принимает»
        self.unreachable = False        # пока стоит — каждый вызов
        self.down_calls = 0             # столько следующих вызовов

    def subs(self) -> list[str]:
        return [c[0] for c in self.calls]

    def __call__(self, sub: str, timeout: float = 7.0, cancel=None, arg=None) -> Reply:
        self.calls.append((sub, timeout, self.clock()))
        self.events.append(sub)
        if sub in ("rpm", "pwr", "dir"):
            check_value(sub, arg)          # как настоящая run_gearcube: вне пределов — ошибка
            self.args.append((sub, arg))
        elif arg is not None:
            raise ValueError("лишнее значение")
        if cancel is not None and cancel.is_set():
            return Reply(False, False, None, "прервано (система засыпает)", cancelled=True)
        if self.unreachable or self.down_calls > 0:
            self.down_calls = max(0, self.down_calls - 1)
            self.clock.advance(0.1)
            return Reply(False, False, None, "OSError: [Errno 101] Network is unreachable", 0.1)
        if not self.online:
            self.clock.advance(min(timeout, 6.0))
            return Reply(False, False, None, "Плата не ответила за 6 с (60 пакетов на 192.0.2.1:4210).",
                         min(timeout, 6.0))
        if sub == "start" and self.fail_starts > 0:
            self.fail_starts -= 1
            self.clock.advance(min(timeout, 6.0))
            return Reply(False, False, None, "Плата не ответила за 6 с.", min(timeout, 6.0))
        self.clock.advance(0.1)
        if self.nomega:
            r = parse_reply(f"NOMEGA run={self.run} rpm={self.rpm:.2f} dir={self.dir} pwr={self.pwr} "
                            f"now=0.00", "", 1)
            r.seconds = 0.1
            return r
        if sub == "stop":
            self.run = 0
        elif sub == "start":
            self.run = 1
        elif sub in ("rpm", "pwr", "dir") and sub not in self.ignore:
            setattr(self, sub, check_value(sub, arg)[0])
        now = self.rpm * self.dir if self.run else 0.0
        r = parse_reply(f"OK run={self.run} rpm={self.rpm:.2f} dir={self.dir} pwr={self.pwr} "
                        f"now={now:.2f}   (отправлено пакетов: 1, 0.0 с)", "", 0)
        r.seconds = 0.1
        return r


def make_controller(tmp: str, clock: Clock, board: FakeBoard, enabled: bool = True) -> Controller:
    cfg = {"enabled": enabled, "maybe_away_min": 5, "likely_away_min": 10}
    return Controller(runner=board, store=Store(Path(tmp) / "state.json"),
                      journal=Journal(Path(tmp) / "journal.log", clock=clock), clock=clock,
                      wait=clock.wait, config=lambda: cfg)


def fake_gearcube(tmp: str, behaviour: str) -> Path:
    """Поддельная команда gearcube для «сухого запуска»: пишет вызовы в calls.log.
    behaviour: ok | hang | silent | nomega | crash | flaky (первые 2 вызова — crash, потом ok)."""
    path = Path(tmp) / "gearcube"
    log = Path(tmp) / "calls.log"
    path.write_text(textwrap.dedent(f"""\
        #!{sys.executable}
        import sys, time
        sub = sys.argv[1]
        val = sys.argv[2] if len(sys.argv) > 2 else ""
        with open({str(log)!r}, "a") as f:
            f.write(sub + ("=" + val if val else "") + "\\n")
        b = {behaviour!r}
        if b == "flaky":
            with open({str(log)!r}) as f:
                b = "crash" if len(f.read().split()) <= 2 else "ok"
        if b == "hang":
            time.sleep(30)
        elif b == "silent":
            print("Плата не ответила за 6 с (60 пакетов на 192.0.2.1:4210).")
            sys.exit(1)
        elif b == "nomega":
            print("NOMEGA run=0 rpm=2.50 dir=1 pwr=200 now=0.00   (отправлено пакетов: 1, 0.0 с)")
            sys.exit(1)
        elif b == "crash":
            sys.stderr.write("Traceback...\\nOSError: [Errno 101] Network is unreachable\\n")
            sys.exit(1)
        else:
            run = 0 if sub == "stop" else 1
            rpm = float(val) if sub == "rpm" else 2.5
            pwr = int(val) if sub == "pwr" else 200
            d = int(val) if sub == "dir" else 1
            print(f"OK run={{run}} rpm={{rpm:.2f}} dir={{d}} pwr={{pwr}} now=2.50   (отправлено пакетов: 2, 0.1 с)")
    """))
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def calls_of(tmp: str) -> list[str]:
    try:
        return Path(tmp, "calls.log").read_text().split()
    except OSError:
        return []


def quiet() -> None:
    """Заглушить строки журнала датчика в выводе тестов."""
    import sensor
    sensor.log = lambda msg: None


os.environ.setdefault("HEATHER_SOCKET", "/nonexistent/heather-test.sock")
