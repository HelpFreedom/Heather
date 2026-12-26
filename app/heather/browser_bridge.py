"""Shared browser validation, verified transfers and local read-only research socket."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import ipaddress
import json
import os
import re
import socket
import stat
from collections.abc import Callable
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

from . import browser_accounts
from . import browser_downloads as downloads

READ_SOCKET = "browser.sock"
MAX_READ = 160_000
TAB = re.compile(r"[A-Za-z0-9_-]{1,80}")
SECRET = re.compile(r"token|passw|session|authorization|credential|secret|api[_-]?key|signature", re.I)
CONTROL = re.compile(r"[\x00-\x20\x7f\\]")
OPS = {"status", "connect", "share", "search", "read", "open", "inspect", "scroll", "follow", "requests", "screenshot",
       "list", "windows", "navigate", "click", "fill", "close", "select", "search_site", "download", "download_status", "work_account"}

# These descriptions may enter the assignment history. Keep them independent of page text,
# transport error strings, URL parameters and account identifiers.
FIREFOX_DIAGNOSTICS = {
    "connect_first": "Firefox не подключён. Для запроса разрешения используй connect. Не запускай браузер другими средствами.",
    "ordinary_running": "Обычный Firefox уже открыт без управления. Закрой его сам, когда удобно, затем попроси подключиться.",
    "profile_ambiguous": "Не удалось однозначно выбрать обычный профиль Firefox.",
    "session_busy": "Firefox уже управляется другой сессией.",
    "declined": "Разрешение не получено. Не повторяй запрос без новой просьбы.",
    "superseded": "Поручение или окно изменилось. Запуск отменён.",
    "launch_failed": "Firefox не удалось запустить.",
    "choose_tab": "Оставь одно окно Firefox с нужной открытой обычной вкладкой.",
    "paused": "Firefox ждёт разблокировки экрана или завершения записи.",
    "blocked": "Проверка публичного адреса остановила этот переход.",
    "document_blocked": "Режим публичного чтения отклонил адрес страницы или перенаправления. Такое возможно, например, для пути входа или адреса с данными доступа.",
    "request_blocked": "Режим публичного чтения отклонил конкретный сетевой запрос.",
    "non_public": "Адрес не принадлежит публичной сети либо имеет локальное имя.",
    "dns_unverified": "Не удалось подтвердить публичный IP по DNS. HTTP-ответ страницы неизвестен.",
    "address_unverified": "Firefox не подтвердил сетевой адрес соединения со страницей.",
    "response_non_public": "Firefox сообщил о непубличном адресе соединения.",
    "proxy_unverified": "Firefox не подтвердил прямое соединение со страницей.",
    "network_error": "Firefox не получил подтверждённый ответ по сети.",
    "certificate_error": "Firefox не смог проверить сертификат соединения.",
    "http_auth_required": "Сервер вернул HTTP 401. Этот ресурс требует авторизации.",
    "http_forbidden": "Сервер вернул HTTP 403 и отказал в этом запросе.",
    "http_rate_limited": "Сервер вернул HTTP 429 и ограничил частоту запросов. Дай сервису время.",
    "http_server_error": "Сервер вернул ошибку HTTP 5xx при обработке запроса.",
    "http_denied": "Firefox сообщил об отказе при обращении к ресурсу. Точный HTTP-статус не передан.",
    "http_error": "Сервер вернул ошибку HTTP при обращении к ресурсу.",
    "search_challenge": "Поисковик запросил проверку пользователя.",
    "timeout": "Истекло время ожидания ответа Firefox. Доступность страницы остаётся неизвестной.",
    "page_inaccessible": "Firefox не смог исследовать содержимое этой вкладки.",
    "document_changed": "Во время действия изменился документ во вкладке.",
    "unsafe_target": "Выбранный адрес или элемент не подходит для операции в этом режиме Firefox.",
    "target_unavailable": "Firefox не обнаружил подходящий видимый элемент в текущем документе.",
    "form_unavailable": "Firefox не подтвердил поддерживаемую форму с указанными полями и адресом отправки.",
    "interactive_registration": "Firefox обнаружил форму с дополнительным обязательным действием.",
    "work_outcome_unknown": "Firefox не подтвердил исход уже отправленного действия с аккаунтом.",
    "bad_argument": "Firefox отклонил параметры действия.",
    "busy": "Firefox занят другой операцией.",
    "no_window": "Для перехода требуется обычное окно Firefox.",
    "window_missing": "Выбранное обычное окно Firefox недоступно. Обнови список через windows.",
    "limit": "Все вкладки Хизер для исследований заняты.",
    "tab_missing": "Вкладка Хизер уже закрыта или недоступна.",
    "invalid_selector": "Firefox не принял указатель на видимый элемент.",
    "screenshot_unavailable": "Firefox не смог получить снимок вкладки.",
    "screenshot_size": "Снимок вкладки превышает размер сообщения.",
    "work_permission": "Firefox не подтвердил рабочий контейнер Хизер.",
    "work_container_required": "Подключи рабочий контейнер в обычном Firefox.",
    "transfer_lost": "В этой сессии Firefox отсутствует незавершённая загрузка.",
    "size": "Получен пустой документ или документ больше допустимого размера.",
    "html_instead_of_document": "По адресу выгрузки получена HTML-страница.",
    "download_required": "Для файла используй действие download и укажи ожидаемый формат.",
    "unknown_operation": "Firefox не поддерживает запрошенное действие.",
    "source_unverifiable": "Firefox не подтвердил публичный адрес, пригодный для ссылки на материал.",
    "navigation_limit": "Страница исчерпала бюджет сетевых запросов исследовательской вкладки.",
    "unavailable": "Подключение Firefox недоступно.",
    "browser_error": "Firefox не сообщил подтверждённую причину сбоя.",
}


def native_failure(reply):
    error = reply.get("error")
    code = error.get("code") if isinstance(error, dict) else None
    if not isinstance(code, str) or code not in FIREFOX_DIAGNOSTICS:
        code = "browser_error"
    return failure(code, FIREFOX_DIAGNOSTICS[code])


def failure(code: str, message: str) -> dict:
    return {"ok": False, "error": {"code": code, "message": message}}


def public_host(value: str) -> bool:
    host = value.lower().rstrip(".")
    try:
        return ipaddress.ip_address(host).is_global
    except ValueError:
        return bool("." in host and not host.endswith((".localhost", ".local", ".internal", ".lan", ".home", ".onion")))


def _public_host(url: str) -> tuple[str, str]:
    if not isinstance(url, str) or not url or len(url) > 1800 or CONTROL.search(url):
        return "", "document_blocked"
    try:
        parts = urlsplit(url)
        if (parts.scheme not in ("http", "https") or parts.username is not None
                or not parts.hostname
                or parts.port not in (None, 443 if parts.scheme == "https" else 80)
                or any(SECRET.search(key) for key, _ in parse_qsl(parts.query, max_num_fields=40))):
            return "", "document_blocked"
        if not public_host(parts.hostname):
            return "", "non_public"
        return parts.hostname, ""
    except ValueError:
        return "", "document_blocked"


def url_host(url: str) -> str:
    return _public_host(url)[0]


async def public_url_error(url: str) -> str:
    host, reason = _public_host(url)
    if not host:
        return reason
    try:
        rows = await asyncio.wait_for(asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM), 2.5)
        if not rows:
            return "dns_unverified"
        return "" if all(ipaddress.ip_address(row[4][0]).is_global for row in rows) else "non_public"
    except (OSError, TimeoutError, ValueError):
        return "dns_unverified"


def packet(value: dict) -> bytes:
    return (json.dumps(value, ensure_ascii=False, separators=(",", ":")) + "\n").encode()


def status_of(reply: dict) -> str:
    if reply.get("ok"):
        return "ok"
    return str((reply.get("error") or {}).get("code") or "browser_error")


def screenshot_data(result: dict) -> str:
    data = result.get("data_base64")
    if (result.get("mime_type") != "image/jpeg" or not isinstance(data, str)
            or not data.startswith("/9j/") or len(data) > 700_000):
        return ""
    try:
        decoded = base64.b64decode(data, validate=True)
    except ValueError:
        return ""
    return data if decoded.endswith(b"\xff\xd9") else ""


def bounded_read(result: dict, *, max_links: int = 12) -> dict:
    links = result.get("links")
    page = {"url": result.get("url", ""), "title": str(result.get("title", ""))[:300],
            "text": str(result.get("text", ""))[:24_000],
            "snippets": [str(item.get("text", ""))[:1800] for item in result.get("snippets", [])[:6]
                         if isinstance(item, dict)] if isinstance(result.get("snippets"), list) else [],
            "links": []}
    for item in links[:max_links] if isinstance(links, list) else ():
        if not isinstance(item, dict):
            continue
        label = str(item.get("text", ""))[:160]
        ref = item.get("ref")
        if url_host(item.get("url")):
            link = {"url": item["url"], "text": label}
        elif isinstance(ref, str) and TAB.fullmatch(ref):
            link = {"text": label}
        else:
            continue
        if isinstance(ref, str) and TAB.fullmatch(ref):
            link["ref"] = ref
        if item.get("kind") in ("content", "section", "navigation", "external"):
            link["kind"] = item["kind"]
        page["links"].append(link)
    tab = result.get("tab")
    if isinstance(tab, str) and TAB.fullmatch(tab):
        page["tab"] = tab
    if result.get("readiness") in ("ready", "partial"):
        page["readiness"] = result["readiness"]
    if result.get("waiting") is True:
        page["waiting"] = True
    revision = result.get("document_revision")
    if type(revision) is int and 0 <= revision <= 1_000_000:
        page["document_revision"] = revision
    if result.get("overlay") is True:
        page["overlay"] = True
    scroll = result.get("scroll")
    if isinstance(scroll, dict):
        position, maximum = scroll.get("position"), scroll.get("maximum")
        if type(position) is int and type(maximum) is int and 0 <= position <= maximum <= 100_000_000:
            page["scroll"] = {"position": position, "maximum": maximum}
    controls = result.get("controls")
    if isinstance(controls, list):
        page["controls"] = []
        for item in controls[:12]:
            if not isinstance(item, dict):
                continue
            kind, selector = item.get("kind"), item.get("selector")
            if kind in ("details", "search", "download") and isinstance(selector, str) and re.fullmatch(
                    r"@[a-f0-9-]{36}|#[a-zA-Z][a-zA-Z0-9_-]{0,79}(?: > summary)?|details > summary|input\[(?:type='search'|role='searchbox')\]", selector):
                control = {"kind": kind, "selector": selector, "label": str(item.get("label", ""))[:160]}
                if kind == "details" and type(item.get("expanded")) is bool:
                    control["expanded"] = item["expanded"]
                if kind == "search" and item.get("site_search") is True:
                    control["site_search"] = True
                page["controls"].append(control)
    policy = result.get("cache_policy")
    if isinstance(policy, dict):
        fresh_for = policy.get("fresh_for")
        revalidate = policy.get("requires_revalidation")
        if type(fresh_for) is int and 0 <= fresh_for <= 86_400 and type(revalidate) is bool:
            page["cache_policy"] = {"fresh_for": fresh_for, "requires_revalidation": revalidate}
    return page


class BrowserBridge:
    def __init__(self, runtime: Path, allowed: Callable[[], bool] = lambda: True):
        self.runtime = runtime
        self.allowed = allowed
        self._opening = asyncio.Lock()
        self.servers = []
        self.work_exports: dict[str, tuple[str, str, frozenset[str]]] = {}
        self.serial = asyncio.Lock()
        self.peers: set[asyncio.StreamWriter] = set()

    async def start(self):
        path = self.runtime / READ_SOCKET
        if not self._prepare_socket(path):
            raise OSError("browser socket path in use")
        self.servers.append(await asyncio.start_unix_server(self._read_peer, path=str(path), limit=8192))
        path.chmod(0o600)

    @staticmethod
    def _prepare_socket(path: Path) -> bool:
        try:
            entry = path.lstat()
        except FileNotFoundError:
            return True
        if entry.st_uid != os.getuid() or not stat.S_ISSOCK(entry.st_mode):
            return False
        with socket.socket(socket.AF_UNIX) as probe:
            probe.settimeout(.15)
            try:
                probe.connect(str(path))
            except ConnectionRefusedError:
                path.unlink(missing_ok=True)
                return True
        return False

    async def close(self) -> None:
        for server in self.servers:
            server.close()
        for peer in list(self.peers):
            peer.close()
        await asyncio.gather(*(server.wait_closed() for server in self.servers))
        self.servers.clear()

    @property
    def connected(self) -> bool:
        return False

    @property
    def account_container_connected(self) -> bool:
        return self.connected

    async def _read_peer(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.peers.add(writer)
        try:
            request = json.loads(await asyncio.wait_for(reader.readline(), 2))
            if not isinstance(request, dict) or request.get("op") not in ("read", "status"):
                reply = failure("forbidden", "Этот сокет принимает только чтение публичных страниц.")
            else:
                args = request.get("args") or {}
                if isinstance(args, dict):
                    args = {k: v for k, v in args.items() if k != "window"}
                reply = await self.call(request["op"], args, wait=False)
                if request["op"] == "read" and reply["ok"]:
                    if reply["result"].get("readiness") == "partial":
                        reply = failure("timeout", "Firefox не подтвердил готовность страницы.")
                    else:
                        reply["result"] = bounded_read(reply["result"])
            data = packet(reply)
            writer.write(data if len(data) <= MAX_READ else packet(failure("too_large", "Ответ слишком велик.")))
            await writer.drain()
        except (OSError, ValueError, TimeoutError, RecursionError):
            pass
        finally:
            self.peers.discard(writer)
            writer.close()

    async def _download(self, op, args):
        scope = args.get("_assignment")
        try:
            if op == "download":
                tab, selector, url = args.get("tab"), args.get("selector"), args.get("url")
                if (tab is not None and (not isinstance(tab, str) or not TAB.fullmatch(tab))
                        or selector and not tab or bool(selector) == bool(url)):
                    return failure("invalid", "Нужна вкладка и один источник: адрес или видимая кнопка выгрузки.")
                spec = {"format": args.get("format")}
                if tab:
                    spec["tab"] = tab
                if selector:
                    if not isinstance(selector, str) or not re.fullmatch(r"@[a-f0-9-]{36}|#[A-Za-z][A-Za-z0-9_-]{0,79}", selector):
                        return failure("invalid", "Используй идентификатор кнопки выгрузки из inspect.")
                    spec["selector"] = selector
                else:
                    if reason := await public_url_error(url):
                        return failure(reason, FIREFOX_DIAGNOSTICS[reason])
                    spec["url"] = url
                transfer = downloads.id_for(scope, spec)
            else:
                transfer = args.get("transfer")
            async with self.serial:
                row = await asyncio.to_thread(downloads.receipt, scope, transfer)
                if row and row.get("state") == "complete":
                    return {"ok": True, "result": row}
                if op == "download_status" and not row:
                    return failure("unknown_transfer", "Такой загрузки в этой рабочей папке нет.")
                check = args.get("_still_current")
                if not self.connected or not self.allowed() or callable(check) and not check():
                    return failure("unavailable", "Firefox сейчас недоступен. Статус получения файла не подтверждён.")
                if op == "download" and (not row or row.get("state") == "interrupted"):
                    tab = spec.get("tab", "")
                    if tab.startswith("w-"):
                        grant = self.work_exports.get(tab)
                        if not grant or grant[0] != scope or spec.get("selector") not in grant[2]:
                            return failure("work_export_required", "Открой resource и выбери показанную кнопку выгрузки.")
                    row = {"id": transfer, "state": "fetching", "format": spec["format"], "profile":
                           "container" if spec.get("tab", "").startswith("w-") else "public"}
                    await asyncio.to_thread(downloads.persist, scope, row)
                    reply = await self._send("download", {**spec, "transfer": transfer}, 12)
                    if not reply.get("ok"):
                        problem = native_failure(reply)["error"]
                        code = problem["code"]
                        if code not in ("unavailable", "timeout"):
                            await asyncio.to_thread(downloads.persist, scope, {**row, "state": "interrupted", "reason": code})
                        return failure(code, problem["message"] + " Проверь статус загрузки по ID " + transfer)
                if row["state"] == "interrupted":
                    return {"ok": True, "result": row}
                try:
                    data = await downloads.receive(self._send, row)
                    if isinstance(data, dict):
                        return {"ok": True, "result": row}
                    parsed = await asyncio.to_thread(downloads.parse_file, data, row["format"])
                except downloads.InvalidDownload as err:
                    row = {**row, "state": "interrupted", "reason": str(err)}
                    await asyncio.to_thread(downloads.persist, scope, row)
                    return {"ok": True, "result": row}
                if not self.allowed() or callable(check) and not check():
                    return failure("superseded", "Поручение изменилось до сохранения файла.")
                row.update(state="complete", bytes=len(data), sha256=hashlib.sha256(data).hexdigest(), content=parsed)
                await asyncio.to_thread(downloads.persist, scope, row, data)
                row = await asyncio.to_thread(downloads.receipt, scope, transfer)
                return {"ok": True, "result": row}
        except (downloads.InvalidDownload, OSError, ValueError, TimeoutError):
            return failure("download_unverified", "Не удалось подтвердить файл в рабочей папке.")

    async def call(self, op: str, args: dict, *, wait=True) -> dict:
        if not isinstance(op, str) or op not in OPS or not isinstance(args, dict):
            return failure("invalid", "Неизвестная команда Firefox.")
        if op == "search":
            from .study_sources import google_search
            url = google_search(args.get("query"))
            if not url:
                return failure("invalid", "Нужна короткая публичная поисковая фраза без личных данных.")
            args = {**args, "url": url}
            op = "read"
        check = args.get("_still_current")
        if callable(check) and not check():
            return failure("superseded", "К моменту открытия окна ход изменился.")
        if op == "work_account":
            return await browser_accounts.call(self, args)
        if op in ("download", "download_status"):
            return await self._download(op, args)
        if op == "status":
            return {"ok": True, "result": {"connected": self.connected, "busy": self.serial.locked()}}
        if not self.allowed():
            return failure("paused", "Firefox ждёт разблокировки экрана или завершения записи.")
        if not self.connected:
            return failure("unavailable", "Подключение к Firefox отсутствует.")
        if self.serial.locked() and not wait:
            return failure("busy", "Firefox уже читает другую страницу.")
        clean = {}
        timeout = 6
        if "window" in args:
            window = args["window"]
            if op not in ("open", "read") or type(window) is not int or not 0 <= window <= 2**31 - 1:
                return failure("invalid", "Укажи номер обычного окна Firefox для open, read или search.")
            clean["window"] = window
        if op in ("open", "read", "navigate"):
            url = args.get("url")
            if reason := await public_url_error(url):
                return failure(reason, FIREFOX_DIAGNOSTICS[reason])
            clean["url"] = url
            if op == "open" and args.get("reuse") == "study":
                clean["reuse"] = "study"
        if op not in ("open", "read", "list", "windows"):
            tab = args.get("tab")
            if not isinstance(tab, str) or not TAB.fullmatch(tab):
                return failure("invalid", "Нужен идентификатор вкладки Хизер.")
            clean["tab"] = tab
            if op in ("click", "fill", "search_site"):
                selector = args.get("selector")
                if not isinstance(selector, str) or not 0 < len(selector) <= 220:
                    return failure("invalid", "Нужен короткий селектор видимого элемента.")
                clean["selector"] = selector
            if op in ("fill", "search_site"):
                text = args.get("text")
                if (not isinstance(text, str) or not 0 < len(text) <= 180 or any(ord(c) < 32 for c in text)
                        or SECRET.search(text) or re.search(r"\S+@\S+|https?://|\d{7,}", text)):
                    return failure("invalid", "Поле принимает короткую публичную поисковую фразу.")
                clean["text"] = text
        if op in ("open", "read", "navigate", "inspect", "scroll", "follow", "search_site", "click"):
            budget = args.get("timeout_ms")
            default = 8500 if op in ("open", "read", "navigate") else 5000
            budget = min(20_000, max(1500, budget)) if type(budget) is int else default
            clean["timeout_ms"] = budget
            timeout = budget / 1000 + 2
        if op == "follow":
            ref = args.get("ref")
            if not isinstance(ref, str) or not TAB.fullmatch(ref):
                return failure("invalid", "Нужен идентификатор ссылки с текущей страницы.")
            clean["ref"] = ref
        if op == "screenshot" and "expected_url" in args:
            expected_url = args["expected_url"]
            if not url_host(expected_url):
                return failure("invalid", "Нужен адрес наблюдаемой публичной страницы.")
            clean["expected_url"] = expected_url
        if op == "screenshot" and "expected_revision" in args:
            revision = args["expected_revision"]
            if type(revision) is not int or not 0 <= revision <= 1_000_000:
                return failure("invalid", "Некорректная версия наблюдаемой страницы.")
            clean["expected_revision"] = revision
        if op in ("read", "inspect", "scroll") and "wait_for" in args:
            marker = args["wait_for"]
            if (not isinstance(marker, str) or not marker.strip() or len(marker) > 180
                    or re.search(r"[\x00-\x1f\x7f]", marker)):
                return failure("invalid", "Для ожидания нужен короткий фрагмент видимого текста.")
            clean["wait_for"] = marker
        if op == "inspect" and args.get("require_links") is True:
            clean["require_links"] = True
        if op == "scroll":
            delta = args.get("delta_y", 700)
            if type(delta) is not int or not delta or abs(delta) > 1800:
                return failure("invalid", "Прокрутка должна быть от 1 до 1800 пикселей вверх или вниз.")
            clean["delta_y"] = delta
        if not wait and self.serial.locked():
            return failure("busy", "Firefox уже читает другую страницу.")
        try:
            async with asyncio.timeout(timeout + 2):
                async with self.serial:
                    if not self.allowed():
                        return failure("paused", "Firefox ждёт разблокировки экрана или завершения записи.")
                    if callable(check) and not check():
                        return failure("superseded", "Поручение изменилось до перехода в Firefox.")
                    reply = await self._send(op, clean, timeout)
        except TimeoutError:
            return failure("timeout", "Firefox не ответил вовремя.")
        result = reply.get("result")
        if reply.get("ok") is True and isinstance(result, dict):
            if op in ("read", "open", "navigate", "inspect", "scroll", "follow", "search_site"):
                if reason := await public_url_error(result.get("url")):
                    return failure(reason, FIREFOX_DIAGNOSTICS[reason])
            return {"ok": True, "result": result}
        return native_failure(reply)

    async def _send(self, op: str, args: dict, timeout: float) -> dict:
        return failure("unavailable", "Нет подключения к Firefox.")
