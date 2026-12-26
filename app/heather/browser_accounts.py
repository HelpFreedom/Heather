"""Enrollment of Heather's own identity on verified first-party forms. No credentials in MCP results."""
import asyncio
import email
import email.policy
import fcntl
import hashlib
import html
import json
import os
import re
import secrets
import urllib.parse
from contextlib import contextmanager, nullcontext

from . import browser_downloads as files, config


class AccountError(ValueError):
    pass


SITE = re.compile(r"[a-zA-Z][a-zA-Z0-9_-]{0,39}")
PATH = re.compile(r"/[a-zA-Z0-9/_~.%-]{0,180}")
STEPS = {"register", "confirm", "login", "resource"}


EMAIL = re.compile(r"[A-Za-z0-9._+-]{1,64}@[A-Za-z0-9.-]{3,180}")
AUTO = re.compile(r"auto-[0-9a-f]{24}")
SCOPE_ID = re.compile(r"(?:a[1-9][0-9]*-v[1-9][0-9]*|message-[0-9]+)")   # имя рабочей области
REGISTRY = ".registry"


def _routes(origin, candidate):
    from .browser_bridge import url_host
    if not isinstance(origin, str):
        raise AccountError("invalid_routes")
    local = bool(config.DEV and re.fullmatch(r"http://127\.0\.0\.1:[1-9][0-9]{1,4}", origin))
    if not local and (not url_host(origin) or origin != "https://" + url_host(origin)):
        raise AccountError("invalid_routes")
    paths = {key: candidate.get(key) for key in ("register", "login", "resource")}
    if candidate.get("confirm") is not None:
        paths["confirm"] = candidate["confirm"]
    for key in ("register", "login"):
        paths[key + "_submit"] = candidate.get(key + "_submit", paths[key])
    if any(not isinstance(path, str) or not PATH.fullmatch(path) or path.startswith("//")
           or any(v in path for v in ("..", "%", "\\")) for path in paths.values()):
        raise AccountError("invalid_routes")
    return {"origin": origin, "paths": paths, "local": local}


def _pinned():
    try:
        data = json.loads((config.ROOT / "config/browser-work-sites.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}, "missing"
    except (OSError, ValueError):
        return {}, "invalid"
    rows = data.get("accounts") if isinstance(data, dict) else None
    if not isinstance(rows, dict):
        return {}, "invalid"
    result = {}
    origins = set()
    for key, row in rows.items():
        if not SITE.fullmatch(key) or not isinstance(row, dict):
            continue
        try:
            site = _routes(row.get("origin"), row)
        except AccountError:
            continue
        address, sender = row.get("address"), row.get("mail_sender")
        if (not isinstance(address, str) or not EMAIL.fullmatch(address) or not isinstance(sender, str)
                or not EMAIL.fullmatch(sender) or "confirm" not in site["paths"] or site["origin"] in origins):
            continue
        origins.add(site["origin"])
        result[key] = dict(site, address=address, sender=sender)
    return result, ("partial" if len(result) != len(rows) else "configured" if result else "empty")


@contextmanager
def private_dir(alias, *, create=True, lock=True):
    fd = os.open(config.STATE, files.DIR_FLAGS)
    try:
        for part in ("work-accounts", alias):
            if create:
                try:
                    os.mkdir(part, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
            sub = os.open(part, files.DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = sub
        if lock:
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield fd
    finally:
        os.close(fd)


def _registry_json(fd, name, limit):
    try:
        data = json.loads(files._read(fd, name, limit))
        if not isinstance(data, dict):
            raise ValueError("object required")
        return data
    except FileNotFoundError:
        return {}
    except (ValueError, OSError, files.InvalidDownload):
        raise AccountError("registry_unavailable") from None


def _managed():
    try:
        with private_dir(REGISTRY, create=False, lock=False) as fd:
            return _registry_json(fd, "sites.json", 2**20)
    except FileNotFoundError:
        return {}


def _site_list():
    sites, config_status = _pinned()
    origins = {s["origin"] for s in sites.values()}
    for alias, site in _managed().items():
        if not isinstance(site, dict) or not isinstance(site.get("origin"), str):
            raise AccountError("registry_unavailable")
        expected = "auto-" + hashlib.sha256(site["origin"].encode()).hexdigest()[:24]
        if alias != expected or not isinstance(site.get("paths"), dict):
            raise AccountError("registry_unavailable")
        try:
            checked = _routes(site["origin"], site["paths"])
        except AccountError:
            raise AccountError("registry_unavailable") from None
        if (site.get("local") != checked["local"] or site["paths"] != checked["paths"]
                or site.get("identifier") not in ("username", "email") or not isinstance(site.get("address"), str)):
            raise AccountError("registry_unavailable")
        if alias not in sites and site["origin"] not in origins:
            sites[alias] = site
    return sites, config_status


def settings():
    return _site_list()[0]


def _shared_address():
    try:
        with private_dir(REGISTRY, create=False, lock=False) as fd:
            address = _registry_json(fd, "mailbox.json", 1024).get("address")
            if isinstance(address, str) and EMAIL.fullmatch(address):
                return address
    except FileNotFoundError:
        pass
    return None


def configure_mailbox(address):
    if not EMAIL.fullmatch(address):
        raise AccountError("Нужен адрес отдельной рабочей почты Хизер.")
    with private_dir(REGISTRY) as fd:
        current = _registry_json(fd, "mailbox.json", 1024)
        if current and current.get("address") != address:
            raise AccountError("Уже привязан другой рабочий ящик. Смена потребует переноса связанных аккаунтов.")
        try:
            os.mkdir("mail", 0o700, dir_fd=fd)
        except FileExistsError:
            pass
        box = os.open("mail", files.DIR_FLAGS, dir_fd=fd)
        try:
            for part in ("new", "cur", "tmp"):
                try:
                    os.mkdir(part, 0o700, dir_fd=box)
                except FileExistsError:
                    pass
                os.close(os.open(part, files.DIR_FLAGS, dir_fd=box))
            os.fsync(box)
        finally:
            os.close(box)
        files._write(fd, "mailbox.json", json.dumps({"address": address}).encode())
    return config.STATE / "work-accounts" / REGISTRY / "mail"


@contextmanager
def _mail_new(fd, site):
    alias = REGISTRY if site.get("shared_mail") else None
    root = private_dir(alias, create=False, lock=False) if alias else nullcontext(fd)
    try:
        with root as rootfd:
            box = os.open("mail", files.DIR_FLAGS, dir_fd=rootfd)
            try:
                directory = os.open("new", files.DIR_FLAGS, dir_fd=box)
            finally:
                os.close(box)
    except OSError:
        raise AccountError("mailbox_unavailable") from None
    try:
        yield directory
    finally:
        os.close(directory)


def _confirmation(fd, site, after):
    with _mail_new(fd, site) as directory:
        with os.scandir(directory) as entries:
            recent = []
            for entry in entries:
                if len(recent) >= 1000:
                    raise AccountError("mailbox_needs_review")
                if entry.is_file(follow_symlinks=False):
                    recent.append((entry.stat(follow_symlinks=False).st_mtime, entry.name))
        for created, name in sorted(recent, reverse=True)[:100]:
            if created < after - 2:
                continue
            try:
                body = files._read(directory, name, 256 * 1024)
                message = email.message_from_bytes(body, policy=email.policy.default)
                if [a.addr_spec.casefold() for a in message["from"].addresses] != [site["sender"].casefold()]:
                    continue
                if site["address"].casefold() not in [a.addr_spec.casefold() for a in message["to"].addresses]:
                    continue
                part = message.get_body(preferencelist=("plain", "html"))
                payload = part.get_content() if part is not None else ""
            except (OSError, ValueError, AttributeError, LookupError):
                continue
            for link in re.findall(r"""https?://[^\s<>"']{1,1800}""", html.unescape(payload) if isinstance(payload, str) else ""):
                try:
                    url = urllib.parse.urlsplit(link)
                except ValueError:
                    continue
                if (url.scheme + "://" + url.netloc == site["origin"] and url.path == site["paths"]["confirm"]
                        and url.query and not url.fragment and not any(ord(c) < 33 for c in link)):
                    return link
        raise AccountError("awaiting_mail")


def prepare(alias, site, step):
    args = {"site": alias, "step": step, "origin": site["origin"], "paths": site["paths"], "local": site["local"]}
    args["identifier"] = site.get("identifier", "email")
    with private_dir(alias) as fd:
        # Bind stored credentials and enrollment to the original origin/email even after owner config edits.
        pair = hashlib.sha256((site["origin"] + "\n" + site["address"]).encode()).hexdigest()
        args["identity"] = pair
        name = pair + ".key"
        if step in ("register", "login"):
            try:
                secret = files._read(fd, name, 256).decode()
            except FileNotFoundError:
                if step == "login":
                    raise AccountError("no_work_account")
                secret = secrets.token_urlsafe(32)
                files._write(fd, name, secret.encode())
            if step == "register":
                if site.get("identifier") != "username":
                    with _mail_new(fd, site):
                        pass
                try:
                    files._read(fd, pair + ".submitted", 128)
                    raise AccountError("registration_previously_dispatched")
                except FileNotFoundError:
                    pass
            args.update(address=site["address"], password=secret)
        elif step == "confirm":
            if site.get("identifier") == "username":
                raise AccountError("no_mail_step")
            try:
                after = os.stat(pair + ".submitted", dir_fd=fd, follow_symlinks=False).st_mtime
            except FileNotFoundError:
                raise AccountError("no_work_account")
            args["url"] = _confirmation(fd, site, after)
    return args


def mark_dispatch(alias, site, confirmation=None):
    pair = hashlib.sha256((site["origin"] + "\n" + site["address"]).encode()).hexdigest()
    with private_dir(alias) as fd:
        name = pair + ".submitted" if confirmation is None else pair + "-" + hashlib.sha256(confirmation.encode()).hexdigest() + ".confirm"
        try:
            handle = os.open(name, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=fd)
        except FileExistsError:
            raise AccountError("registration_previously_dispatched" if confirmation is None else "confirmation_previously_dispatched")
        os.close(handle)
        os.fsync(fd)


def _diagnostics(bridge, sites, config_status):
    rows = {}
    for alias, site in sites.items():
        identifier = site.get("identifier", "email")
        maildir = "not_required"
        if identifier == "email":
            try:
                if site.get("shared_mail"):
                    with _mail_new(None, site):
                        pass
                else:
                    with private_dir(alias, create=False, lock=False) as fd, _mail_new(fd, site):
                        pass
                maildir = "readable"
            except (OSError, AccountError):
                maildir = "missing"
        rows[alias] = {"identifier": identifier, "maildir": maildir}
    firefox = ("ready" if bridge.account_container_connected and bridge.allowed() else
               "paused" if bridge.account_container_connected else
               "container_unavailable" if bridge.connected else "disconnected")
    return {"sites": sorted(sites), "site_status": rows, "configuration": config_status, "firefox": firefox,
            "shared_mailbox": "configured" if _shared_address() else "unconfigured",
            "next": "Выбери площадку с подходящей формой. Шаг connect проверяет форму и связывает сайт. "
                    "Для username и пароля почтовый ящик не требуется."}


def _save_site(alias, site):
    with private_dir(REGISTRY) as fd:
        rows = _registry_json(fd, "sites.json", 2**20)
        if alias in rows:
            if rows[alias].get("origin") != site["origin"]:
                raise AccountError("registry_unavailable")
            return rows[alias]
        rows[alias] = site
        data = json.dumps(rows, ensure_ascii=False).encode()
        if len(data) > 2**20:
            raise AccountError("registry_unavailable")
        files._write(fd, "sites.json", data)
    return site


async def _connect(bridge, args, sites, active):
    if not SCOPE_ID.fullmatch(args["_assignment"]):
        raise AccountError("assignment_required")
    candidate = {key: args.get(key + "_path") for key in ("register", "login", "resource", "confirm")}
    for key in ("register_submit", "login_submit"):
        if key in args:
            candidate[key] = args[key]
    site = _routes(args.get("origin"), candidate)
    for alias, previous in sites.items():
        if previous["origin"] == site["origin"]:
            return {"ok": True, "result": {"state": "site_connected", "site": alias,
                    "identifier": previous.get("identifier", "email"), "next_step": "register"}}
    alias = "auto-" + hashlib.sha256(site["origin"].encode()).hexdigest()[:24]
    if alias in sites:
        raise AccountError("registry_unavailable")
    user = "heather" + secrets.token_hex(5)
    mail = _shared_address()
    initial_id = mail if candidate.get("confirm") and mail else user
    observation = await bridge._send("work_prepare", {**site, "site": alias, "step": "register",
            "identity": hashlib.sha256((site["origin"] + "\n" + initial_id).encode()).hexdigest(),
            "identifier": "discover", "address": "", "password": ""}, 18)
    result = _observed_form(observation)
    if result.get("identifier") not in ("username", "email"):
        raise AccountError("form_unavailable")
    if result["identifier"] == "email":
        if not mail:
            raise AccountError("working_email_required")
        sender = args.get("mail_sender")
        host = urllib.parse.urlsplit(site["origin"]).hostname
        domain = sender.split("@")[-1].lower() if isinstance(sender, str) else ""
        if (not isinstance(sender, str) or not EMAIL.fullmatch(sender) or "confirm" not in site["paths"]
                or not (domain == host or domain.endswith("." + host))):
            raise AccountError("confirmation_routes_required")
        site.update(identifier="email", address=mail, sender=sender, shared_mail=True)
    else:
        site["paths"].pop("confirm", None)
        site.update(identifier="username", address=user)
    if not active():
        raise AccountError("superseded")
    # A publicly visible dashboard cannot subsequently verify that registration worked.
    baseline = await bridge._send("work_account", {"site": alias, "step": "resource",
            "identity": hashlib.sha256((site["origin"] + "\n" + site["address"]).encode()).hexdigest(),
            "origin": site["origin"], "paths": site["paths"], "local": site["local"]}, 15)
    if not baseline.get("ok"):
        from .browser_bridge import native_failure
        return native_failure(baseline)
    if (baseline.get("result") or {}).get("state") != "login_required":
        raise AccountError("protected_resource_required")
    if not active():
        raise AccountError("superseded")
    site = _save_site(alias, site)
    return {"ok": True, "result": {"state": "site_connected", "site": alias, "identifier": site["identifier"],
                                   "next_step": "register"}}


def _observed_form(observation):
    from .browser_bridge import native_failure
    if not observation.get("ok"):
        reason = native_failure(observation)["error"]["code"]
        raise AccountError("form_unavailable" if reason == "target_unavailable" else reason)
    result = observation.get("result")
    if not isinstance(result, dict):
        raise AccountError("form_unavailable")
    if result.get("state") == "interactive_registration":
        raise AccountError("interactive_registration")
    if result.get("state") != "form_observed":
        raise AccountError("form_unavailable")
    return result


async def call(bridge, args):
    from .browser_bridge import FIREFOX_DIAGNOSTICS, failure, native_failure
    scope = args.get("_assignment")
    if not isinstance(scope, str) or not files.SCOPE.fullmatch(scope):
        return failure("missing_assignment", "Для работы с аккаунтом нужен текущий ход в разговоре.")
    alias, step = args.get("site"), args.get("step")

    def active():
        check = args.get("_still_current")
        return bridge.allowed() and (not callable(check) or check())

    try:
        sites, status = _site_list()
        if step == "list":
            return {"ok": True, "result": _diagnostics(bridge, sites, status)}
        if (step != "connect" and (not isinstance(alias, str) or alias not in sites
                or not isinstance(step, str) or step not in STEPS)):
            return failure("unknown_work_site", "Проверь список рабочих сайтов или привяжи выбранную форму шагом connect.")
        if step == "connect" and status in ("partial", "invalid"):
            raise AccountError("config_needs_review")
        async with bridge.serial:
            if not bridge.account_container_connected:
                return failure("work_container_required", "Открой обычный Firefox с поддержкой рабочего контейнера Хизер.")
            if not active():
                return failure("unavailable", "Firefox сейчас недоступен.")
            if step == "connect":
                # Reload inside the lock. A concurrent turn may already have bound this origin.
                return await _connect(bridge, args, settings(), active)
            site = sites[alias]
            for tab, grant in list(bridge.work_exports.items()):
                if grant[1] == alias:
                    del bridge.work_exports[tab]
            clean = await asyncio.to_thread(prepare, alias, site, step)
            if step == "register":
                # Preflight is read-only. After dispatch an ambiguous transport must never submit again automatically.
                reply = await bridge._send("work_prepare", clean | {"address": "", "password": ""}, 15)
                _observed_form(reply)
            if step == "login":
                observation = await bridge._send("work_account", {"site": alias, "step": "resource", "identity": clean["identity"],
                                                 "paths": site["paths"], "origin": site["origin"], "local": site["local"]}, 15)
                if not observation.get("ok"):
                    problem = native_failure(observation)
                    if problem["error"]["code"] != "http_auth_required":
                        return problem
                elif observation.get("result", {}).get("state") == "resource_open":
                    return {"ok": True, "result": {"state": "resource_available", "note": "Закрытый ресурс уже доступен."}}
            if not active():
                return failure("superseded", "Поручение изменилось до отправки формы.")
            if step in ("register", "confirm"):
                await asyncio.to_thread(mark_dispatch, alias, site, clean.get("url"))
            if not active():
                return failure("superseded", "Поручение изменилось. Проверь состояние перед повтором.")
            reply = await bridge._send("work_account", clean, 18)
            if not reply.get("ok"):
                problem = native_failure(reply)
                if step == "resource":
                    return problem
                unknown = failure("work_outcome_unknown", problem["error"]["message"]
                                  + " Итог действия с аккаунтом остаётся неизвестным. Сверь состояние перед повтором.")
                unknown["error"]["cause"] = problem["error"]["code"]
                return unknown
            result = reply.get("result") or {}
            # Explicit safe fields only. Never forward a redirect URL, title, input, mailbox body or secret.
            if result.get("state") not in ("submitted", "confirmation_visited", "resource_open", "login_required"):
                return failure("work_outcome_unknown", "Для внешнего действия нет подтверждённого наблюдения.")
            view = {"state": result["state"]}
            if result["state"] == "submitted":
                view["next_step"] = ("resource" if step == "login" else
                                     "login" if site.get("identifier") == "username" else "confirm")
            if step == "resource" and result.get("state") == "resource_open":
                tab = result.get("tab")
                if not isinstance(tab, str) or not re.fullmatch(r"w-[a-f0-9-]{36}", tab):
                    return failure("work_unavailable", "Firefox не вернул вкладку документа.")
                from .browser_bridge import bounded_read
                safe = bounded_read({"controls": result.get("controls", [])})
                view.update(tab=tab, controls=[c for c in safe.get("controls", []) if c["kind"] == "download"])
                if not active():
                    return failure("superseded", "Поручение изменилось до открытия ресурса.")
                if tab not in bridge.work_exports and len(bridge.work_exports) >= 4:
                    bridge.work_exports.pop(next(iter(bridge.work_exports)))
                bridge.work_exports[tab] = (scope, alias, frozenset(c["selector"] for c in view["controls"]))
            return {"ok": True, "result": view}
    except (AccountError, OSError, ValueError, TimeoutError) as err:
        code = str(err) if isinstance(err, AccountError) else "work_unavailable"
        messages = {"invalid_routes": "Укажи точный публичный HTTPS-origin и обычные пути регистрации, входа и закрытого ресурса.",
                    "config_needs_review": "В конфигурации закреплённых владельцем сайтов ошибка. Проверь её перед новой привязкой.",
                    "registry_unavailable": "Локальный реестр рабочих аккаунтов недоступен. Сохрани существующие привязки.",
                    "assignment_required": "Подключение нового сайта доступно в текущем разговоре.",
                    "protected_resource_required": "Firefox не подтвердил, что указанный ресурс требует входа. Проверь адрес закрытого кабинета этой площадки.",
                    "superseded": "Ход изменился до привязки сервиса.",
                    "no_mail_step": "Для этой формы предусмотрен вход по имени. Проверь вход и закрытый ресурс.",
                    "form_unavailable": "В видимом Firefox не подтверждена обычная форма регистрации с указанным адресом отправки. Проверь пути и требования площадки.",
                    "interactive_registration": "Форма требует дополнительное действие пользователя или подтверждение условий площадки.",
                    "working_email_required": "Эта форма требует рабочую почту. Для автоматических писем один раз привяжи отдельный ящик Хизер через heather-ctl accounts mailbox. Для иной площадки можно выбрать регистрацию по имени.",
                    "confirmation_routes_required": "Для этой формы нужны проверенные путь подтверждения и адрес отправителя того же домена.",
                    "mailbox_needs_review": "В рабочем Maildir слишком много новых писем. Проверь обработку доставки.",
                    "awaiting_mail": "Рабочий почтовый ящик проверен. Подходящее письмо ещё не пришло.",
                    "mailbox_unavailable": "Рабочий почтовый ящик недоступен, доставка письма пока неизвестна.",
                    "confirmation_previously_dispatched": "Это письмо уже использовано. Проверь вход или доступ к ресурсу.",
                    "no_work_account": "Рабочего аккаунта для этого сайта пока нет.",
                    "registration_previously_dispatched": "Регистрация уже отправлялась. Проверь почту или выполни вход."}
        return failure(code, messages.get(code, FIREFOX_DIAGNOSTICS.get(code, "Рабочий аккаунт или его почта сейчас недоступны.")))
