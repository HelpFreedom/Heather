"""Выбор вложений через системный XDG-портал в главном потоке GLib."""
from __future__ import annotations

import logging
import secrets
from collections.abc import Callable

from gi.repository import Gio, GLib

log = logging.getLogger("heather.ui")
_PORTAL = "org.freedesktop.portal.Desktop"
_DESKTOP = "/org/freedesktop/portal/desktop"
_FAILED = "Не удалось открыть системное окно выбора файлов."


def _local_path(uri: str) -> str:
    path, host = GLib.filename_from_uri(uri)
    if host and host.lower() != "localhost":
        raise ValueError
    return path


def open_files(done: Callable[[list[str], str], None]) -> None:
    """Сообщить результат ровно один раз, в том числе при отмене или остановке портала."""
    try:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    except GLib.Error:
        done([], _FAILED)
        return

    # Подписываемся до OpenFile, чтобы не пропустить быстрый ответ. Это отдельный
    # запрос Хизер, даже когда другие приложения тоже выбирают файлы.
    token = "heather_" + secrets.token_hex(12)
    sender = bus.get_unique_name()[1:].replace(".", "_")
    expected = f"{_DESKTOP}/request/{sender}/{token}"
    watch = 0

    def finish(paths, error=""):
        nonlocal subscription
        if not subscription:
            return
        bus.signal_unsubscribe(subscription)
        subscription = 0
        if watch:
            Gio.bus_unwatch_name(watch)
        done(paths, error)

    def response(_bus, _sender, _path, _interface, _signal, params, *_):
        if params.get_type_string() != "(ua{sv})":
            finish([], _FAILED)
            return
        status, results = params.unpack()
        if status != 0:
            # termfilechooser возвращает 2 и пустой список при выходе из Yazi по q.
            cancelled = status == 1 or (status == 2 and results.get("uris") == [])
            finish([], "" if cancelled else _FAILED)
            return
        try:
            paths = [_local_path(uri) for uri in results.get("uris", [])]
        except (GLib.Error, TypeError, ValueError):
            finish([], "Для вложения выбери локальные файлы.")
            return
        finish(paths)

    def subscribe(path):
        return bus.signal_subscribe(_PORTAL, "org.freedesktop.portal.Request", "Response",
                                    path, None, Gio.DBusSignalFlags.NONE, response)

    def opened(conn, result):
        nonlocal subscription, watch
        try:
            path, = conn.call_finish(result).unpack()
        except GLib.Error as exc:
            log.warning("Портал выбора файлов недоступен: %s", exc.message)
            finish([], _FAILED)
            return
        if not subscription:
            return
        if path != expected:  # старые реализации сами выбирают путь запроса
            bus.signal_unsubscribe(subscription)
            subscription = subscribe(path)
        watch = Gio.bus_watch_name_on_connection(
            bus, _PORTAL, Gio.BusNameWatcherFlags.NONE, None, lambda *_: finish([], _FAILED))

    subscription = subscribe(expected)
    options = {"handle_token": GLib.Variant("s", token), "multiple": GLib.Variant("b", True)}
    # У скрытого слоя layer-shell нет родительского окна для портала.
    bus.call(_PORTAL, _DESKTOP, "org.freedesktop.portal.FileChooser", "OpenFile",
             GLib.Variant("(ssa{sv})", ("", "Прикрепить файлы", options)),
             GLib.VariantType("(o)"), Gio.DBusCallFlags.NONE, 10000, None, opened)
