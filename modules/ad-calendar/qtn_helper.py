"""Помощник записи в календарь QtNotes. Запускается ОТДЕЛЬНЫМ коротким процессом
интерпретатором из venv приложения (Python 3.11), без shell:

    <venv>/bin/python -B -E -s qtn_helper.py   < JSON-запрос на stdin

Пишет в календарь только через код самого приложения (qtnotes.storage.vault), чтобы
правка попала в журнал синхронизации и дошла до телефона. Импортирует только
qtnotes.config, qtnotes.storage.vault/models и (при включённом синке) qtnotes.sync.oplog
и qtnotes.sync.identity — без Qt и без окон.

Чего помощник не делает никогда:
  * не открывает заметки (folders/, blobs/, index.sqlite) — функции заметок не вызываются;
  * не читает приватный ключ устройства: device_id берётся из ОТКРЫТОГО сертификата
    (device_cert.pem) и заранее кладётся в oplog, поэтому identity.ensure_identity()
    (которая читает ключ, а без TPM может перевыпустить личность и сломать сопряжение
    с телефоном) не вызывается;
  * не пишет при включённом шифровании ПИНом (в отдельном процессе хранилище всегда
    заблокировано) — сразу отказ.

Ответ — одна JSON-строка в stdout: {"ok": true, ...} или {"ok": false, "error": "..."}.
"""

import contextlib
import io
import json
import os
import re
import sys

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
OPS = ("add", "update", "delete", "restore")
_REAL_STDOUT = sys.stdout   # ответ идёт сюда, даже пока stdout приложения перехвачен


def _out(obj):
    _REAL_STDOUT.write(json.dumps(obj, ensure_ascii=False) + "\n")
    _REAL_STDOUT.flush()


def _fail(msg):
    _out({"ok": False, "error": msg})
    sys.exit(0)


def _check_name(name):
    if not isinstance(name, str) or not name.strip() or len(name) > 200:
        _fail("плохое название события")
    if any(ord(c) < 32 for c in name):
        _fail("в названии управляющие символы")
    return name


def _check_date(d):
    if not isinstance(d, str) or not DATE_RE.match(d):
        _fail("плохая дата")
    return d


def _check_color(c):
    if not isinstance(c, str) or not COLOR_RE.match(c):
        _fail("плохой цвет")
    return c


def _check_id(i):
    if not isinstance(i, str) or not ID_RE.match(i):
        _fail("плохой id события")
    return i


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    # папка модуля не должна попадать в путь импорта приложения
    sys.path[:] = [p for p in sys.path if p and os.path.abspath(p) != here]
    try:
        req = json.loads(sys.stdin.read(65536))
    except ValueError:
        _fail("плохой запрос")
    if not isinstance(req, dict) or req.get("op") not in OPS:
        _fail("неизвестная операция")
    app_dir = req.get("app_dir")
    if not isinstance(app_dir, str) or not os.path.isfile(
            os.path.join(app_dir, "qtnotes", "storage", "vault.py")):
        _fail("не нашла код QtNotes")
    sys.path.insert(0, app_dir)
    try:
        from qtnotes import config
        from qtnotes.storage import vault
        from qtnotes.storage.models import Event
    except Exception as e:  # noqa: BLE001
        _fail("код QtNotes не импортируется: %s" % type(e).__name__)
    if any(m.split(".")[0] in ("PySide6", "PySide2", "PyQt5", "PyQt6") for m in sys.modules):
        _fail("импорт QtNotes потянул Qt — отказываюсь")
    for fn in ("list_events", "add_event", "update_event", "delete_event", "apply_event_put"):
        if not callable(getattr(vault, fn, None)):
            _fail("в этой версии QtNotes нет vault.%s" % fn)

    if config.encryption_enabled():
        _fail("в QtNotes включено шифрование ПИНом: из отдельного процесса хранилище "
              "заблокировано, писать в календарь не могу")
    expected = req.get("vault")
    if not isinstance(expected, str) or \
            os.path.realpath(str(config.vault_dir())) != os.path.realpath(expected):
        _fail("QtNotes смотрит в другое хранилище, чем модуль — не пишу")

    sync_on = bool(config.sync_enabled())
    if sync_on:
        try:
            from qtnotes.sync import identity, oplog
        except Exception as e:  # noqa: BLE001
            _fail("модуль синхронизации QtNotes не импортируется: %s" % type(e).__name__)
        if not hasattr(oplog, "_local_id") or not callable(
                getattr(identity, "device_id_from_cert_pem", None)):
            _fail("незнакомая версия синхронизации QtNotes — не пишу")
        cert = os.path.join(str(config.device_dir()),
                            getattr(identity, "_CERT_NAME", "device_cert.pem"))
        if not os.path.isfile(cert):
            _fail("нет сертификата устройства QtNotes — без него запись не дойдёт до телефона")
        try:
            with open(cert, "rb") as f:
                oplog._local_id = identity.device_id_from_cert_pem(f.read())
        except Exception as e:  # noqa: BLE001
            _fail("сертификат устройства QtNotes не читается: %s" % type(e).__name__)

    op = req["op"]
    captured = io.StringIO()
    result = {"ok": True, "sync": sync_on}
    try:
        with contextlib.redirect_stdout(captured):
            if op == "add":
                ev = vault.add_event(_check_date(req.get("date")), _check_name(req.get("name")),
                                     _check_color(req.get("color")))
                result["event"] = ev.as_dict()
            elif op == "update":
                eid = _check_id(req.get("id"))
                if not any(e.id == eid for e in vault.list_events()):
                    _fail("события с таким id нет в календаре")
                kw = {}
                if req.get("name") is not None:
                    kw["name"] = _check_name(req["name"])
                if req.get("color") is not None:
                    kw["color"] = _check_color(req["color"])
                if req.get("date") is not None:
                    kw["date"] = _check_date(req["date"])
                if not kw:
                    _fail("нечего менять")
                vault.update_event(eid, **kw)
            elif op == "delete":
                eid = _check_id(req.get("id"))
                if not any(e.id == eid for e in vault.list_events()):
                    _fail("события с таким id нет в календаре")
                vault.delete_event(eid)
            elif op == "restore":
                # вернуть только что созданное событие с ТЕМ ЖЕ id, если его затёрла гонка
                # с приложением; операция синка для него уже записана при add.
                eid = _check_id(req.get("id"))
                if any(e.id == eid for e in vault.list_events()):
                    result["already"] = True
                else:
                    vault.apply_event_put(Event(id=eid, date=_check_date(req.get("date")),
                                                name=_check_name(req.get("name")),
                                                color=_check_color(req.get("color"))))
    except Exception as e:  # noqa: BLE001
        _fail("QtNotes не смог записать: %s" % type(e).__name__)
    if "oplog append failed" in captured.getvalue():
        result["warning"] = ("в календарь записано, но в журнал синхронизации не попало — "
                             "на телефон само не уйдёт")
    _out(result)


if __name__ == "__main__":
    main()
