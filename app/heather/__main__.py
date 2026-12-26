"""Запуск: python3 -m heather [--dev]   (из папки app/, или через systemd-юнит).

Главный поток — GTK (окно, трей). Отдельный поток — asyncio (ядро: claude, датчики, сокет).
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import signal
import sys
import threading


def main() -> None:
    ap = argparse.ArgumentParser(prog="heather")
    ap.add_argument("--dev", action="store_true",
                    help="тестовый режим: отдельное состояние, память только для чтения, без дня рождения")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()
    if args.dev:
        os.environ["HEATHER_DEV"] = "1"

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(name)s: %(message)s" if os.environ.get("INVOCATION_ID")
        else "%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%H:%M:%S", stream=sys.stderr)
    log = logging.getLogger("heather")
    import faulthandler
    faulthandler.register(signal.SIGRTMIN + 7, all_threads=True)   # kill -RTMIN+7 — стеки потоков в журнал (USR1 занят WebKit)

    from . import config
    if not (config.PERSONA.is_file() and (config.HOME / ".claude/settings.json").is_file()):
        ap.error("Сначала выполни python3 -IB scripts/prepare.py из корня проекта.")
    config.ensure_dirs()

    # один экземпляр: если сокет живой — уже запущена
    import socket
    if config.CTL_SOCK.exists():
        s = socket.socket(socket.AF_UNIX)
        try:
            s.connect(str(config.CTL_SOCK))
            log.error("Хизер уже запущена (%s)", config.CTL_SOCK)
            sys.exit(1)
        except OSError:
            config.CTL_SOCK.unlink(missing_ok=True)
        finally:
            s.close()

    import gi
    gi.require_version("Gtk", "3.0")
    from gi.repository import GLib

    from .brain import Core
    from .ui import UI

    loop = asyncio.new_event_loop()
    # GLib.MainLoop, а не Gtk.main: в PyGObject 3.58 Gtk.main_quit() из обработчика
    # сигнала не завершает Gtk.main() (проверено) — и systemctl stop висел бы до SIGKILL
    mainloop = GLib.MainLoop()
    ui = UI()
    ui.mainloop = mainloop
    core = Core(loop, ui)
    ui.attach(core)
    started = threading.Event()
    failed: list[BaseException] = []

    def run_core() -> None:
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(core.start())
        except BaseException as e:  # noqa: BLE001
            failed.append(e)
            log.exception("ядро не запустилось")
            started.set()
            GLib.idle_add(mainloop.quit)
            return
        started.set()
        loop.run_forever()

    t = threading.Thread(target=run_core, name="core", daemon=True)
    t.start()
    started.wait(30)

    def shutdown(*_a) -> bool:
        log.info("завершение…")
        mainloop.quit()
        return False

    try:
        gi.require_version("GLibUnix", "2.0")
        from gi.repository import GLibUnix
        add_signal = GLibUnix.signal_add
    except (ValueError, ImportError):
        add_signal = GLib.unix_signal_add
    add_signal(GLib.PRIORITY_HIGH, signal.SIGTERM, shutdown)
    add_signal(GLib.PRIORITY_HIGH, signal.SIGINT, shutdown)
    if not failed:
        mainloop.run()

    # остановка ядра
    if loop.is_running():
        fut = asyncio.run_coroutine_threadsafe(core.stop(), loop)
        try:
            fut.result(timeout=10)
        except Exception:  # noqa: BLE001
            log.exception("остановка ядра")
        loop.call_soon_threadsafe(loop.stop)
        t.join(5)
    log.info("Хизер уснула")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
