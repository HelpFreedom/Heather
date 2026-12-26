"""Firefox WebDriver BiDi. No extension, personal tab handles or credentials in model arguments."""
from __future__ import annotations

import asyncio
import base64
import configparser
import hashlib
import json
import os
import re
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urldefrag, urlsplit

try:
    from websockets.exceptions import WebSocketException
except ImportError:  # Report a missing optional dependency on connect, not at daemon startup.
    class WebSocketException(Exception):
        pass

from . import browser_bridge as bridge, browser_downloads as files, config

SCRIPT_DIR = config.ROOT / "browser"


class Problem(Exception):
    pass


def profile() -> Path | None:
    paths = set()
    for root in (Path.home() / ".config/mozilla/firefox", Path.home() / ".mozilla/firefox"):
        ini = configparser.ConfigParser(interpolation=None)
        ini.read(root / "installs.ini")
        for section in ini.sections():
            value = ini.get(section, "Default", fallback="")
            if value and (root / value).is_dir():
                paths.add((root / value).resolve())
    if len(paths) > 1:
        raise Problem("profile_ambiguous")
    return next(iter(paths), None)


def endpoint(directory):
    """Only a loopback listener owned by the distribution Firefox holding this profile's lock."""
    if directory is None:
        return None
    try:
        pid = int(re.fullmatch(r".*:\+([1-9]\d*)", os.readlink(directory / "lock"))[1])
        proc = Path(f"/proc/{pid}")
        exe = (proc / "exe").resolve(strict=True)
        if proc.stat().st_uid != os.getuid() or not exe.samefile("/usr/lib/firefox/firefox"):
            return None
    except (OSError, TypeError, ValueError):
        return None
    try:
        info = json.loads((directory / "WebDriverBiDiServer.json").read_text())
        port = info["ws_port"]
        if type(port) is not int or info["ws_host"] != "127.0.0.1" or not 0 < port < 65536:
            return False
        sockets = {f"socket:[{row[9]}]" for line in (proc / "net/tcp").read_text().splitlines()[1:]
                   if len(row := line.split()) > 9 and row[1] == f"0100007F:{port:04X}" and row[3] == "0A"}
        for fd in (proc / "fd").iterdir():
            try:
                if os.readlink(fd) in sockets:
                    return pid, port
            except FileNotFoundError:
                continue
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return False  # Ordinary Firefox already open, never kill it or launch a second copy.


@dataclass
class Tab:
    context: str
    key: str
    origin: str = ""
    url: str = ""
    revision: int = 0
    links: dict = field(default_factory=dict)
    requests: dict = field(default_factory=dict)
    post: str = ""
    status: int = 0
    intercept: str = ""
    realm: str = ""


class Session:
    """One reader dispatches replies and services network events while a navigation is pending."""
    def __init__(self, socket, allowed):
        self.socket = socket
        self.allowed = allowed
        self.seq = 0
        self.pending = {}
        self.tabs = {}
        self.contexts = {}
        self.handlers = set()
        self.reader = asyncio.create_task(self._receive())

    async def call(self, method, **params):
        if self.reader.done():
            raise Problem("unavailable")
        self.seq += 1
        seq = self.seq
        future = asyncio.get_running_loop().create_future()
        self.pending[seq] = future
        try:
            await self.socket.send(json.dumps(dict(id=seq, method=method, params=params)))
            async with asyncio.timeout(25):
                return await future
        except Problem as exc:
            if str(exc) in ("tab_missing", "window_missing"):
                context = params.get("context") or (params.get("target") or {}).get("context")
                self.forget_tab(context)
            raise
        finally:
            self.pending.pop(seq, None)

    async def _receive(self):
        try:
            async for raw in self.socket:
                message = json.loads(raw)
                if message.get("type") == "event":
                    self._event(message["method"], message["params"])
                    continue
                future = self.pending.get(message.get("id"))
                if future and not future.done():
                    if message.get("type") == "success":
                        future.set_result(message["result"])
                    else:
                        code = {"no such frame": "tab_missing", "no such window": "window_missing",
                                "timeout": "timeout", "session not created": "session_busy"}.get(message.get("error"))
                        future.set_exception(Problem(code or "browser_error"))
        except (OSError, ValueError, KeyError, WebSocketException):
            pass
        finally:
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(Problem("unavailable"))

    def forget_tab(self, context):
        tab = self.contexts.pop(context, None)
        if tab:
            self.tabs.pop(tab.key, None)
            tab.links.clear()
            tab.url = tab.realm = ""

    async def synchronize_tabs(self):
        # Событие закрытия могло потеряться. Не импортируем личные вкладки из дерева.
        live = {row["context"] for row in await self.tree()}
        for context in set(self.contexts) - live:
            self.forget_tab(context)

    def _event(self, method, params):
        tab = self.contexts.get(params.get("context"))
        if method == "network.beforeRequestSent" and params.get("isBlocked"):
            task = asyncio.create_task(self._route(tab, params))
            self.handlers.add(task)
            task.add_done_callback(self.handlers.discard)
        if not tab:
            return
        if method == "browsingContext.contextDestroyed":
            self.forget_tab(tab.context)
        if method == "browsingContext.navigationStarted":
            tab.revision += 1
            tab.links.clear()
            tab.status = 0
            tab.realm = ""
            tab.url = ""
        if method == "network.responseStarted":
            status = int(params["response"]["status"])
            group = str(status // 100) + "xx"
            tab.requests[group] = tab.requests.get(group, 0) + 1
            if params.get("navigation"):
                tab.status = status

    async def _route(self, tab, event):
        request = event["request"]
        try:
            address = request["url"]
            allowed = False
            if tab and self.allowed():
                method = request["method"]
                if tab.origin:
                    allowed = (origin(address) == tab.origin and
                               (method in ("GET", "HEAD") or method == "POST" and tab.post == address))
                    if method == "POST":
                        tab.post = ""
                elif method in ("GET", "HEAD", "OPTIONS"):
                    allowed = not await bridge.public_url_error(address)
            await self.call("network.continueRequest" if allowed and self.allowed() else "network.failRequest",
                            request=request["request"])
        except (TimeoutError, Problem, OSError, ValueError, WebSocketException):
            pass

    async def end(self):
        try:
            if not self.reader.done():
                async with asyncio.timeout(2):
                    await self.call("session.end")
        except Exception:
            pass
        try:
            await self.socket.close()
        except (OSError, WebSocketException):
            pass
        self.reader.cancel()
        for task in list(self.handlers):
            task.cancel()
        await asyncio.gather(self.reader, *self.handlers, return_exceptions=True)

    async def tree(self):
        return (await self.call("browsingContext.getTree", maxDepth=0))["contexts"]

    async def new(self, group, user_context, reference=None, site=""):
        if len(self.tabs) >= 12:
            raise Problem("limit")
        params = {"type": "tab", "userContext": user_context}
        if reference:
            params["referenceContext"] = reference
        context = (await self.call("browsingContext.create", **params))["context"]
        tab = Tab(context, ("w-" if site else "h-") + str(uuid.uuid4()), site)
        self.tabs[tab.key] = self.contexts[context] = tab
        try:
            await self.call("session.subscribe", contexts=[context], events=[
                "network.beforeRequestSent", "network.responseStarted", "browsingContext.contextDestroyed",
                "browsingContext.navigationStarted"])
            rule = await self.call("network.addIntercept", contexts=[context], phases=["beforeRequestSent"])
            tab.intercept = rule["intercept"]
            return tab
        except BaseException:
            self.tabs.pop(tab.key, None)
            self.contexts.pop(context, None)
            await self.call("browsingContext.close", context=context)
            raise

    async def evaluate(self, tab, function, *args, remember=True):
        # Only trusted local functions. Values are passed as data, never as JavaScript.
        wrapper = "async raw => JSON.stringify(await (" + function + ")(...JSON.parse(raw)))"
        response = await self.call("script.callFunction", functionDeclaration=wrapper,
                                   target={"context": tab.context, "sandbox": "heather"},
                                   arguments=[{"type": "string", "value": json.dumps(args)}],
                                   awaitPromise=True)
        if response.get("type") != "success":
            raise Problem("page_inaccessible")
        if remember:
            if tab.realm and tab.realm != response["realm"]:
                raise Problem("document_changed")
            tab.realm = response["realm"]
        result = json.loads(response["result"]["value"])
        if isinstance(result, dict):
            if result.get("error"):
                raise Problem(result["error"])
            if result.get("httpStatus"):
                check_http(result["httpStatus"])
        return result


def origin(url):
    parts = urlsplit(url)
    return parts.scheme + "://" + parts.netloc


def check_http(status):
    if status >= 400:
        raise Problem({401: "http_auth_required", 403: "http_forbidden", 429: "http_rate_limited"}.get(
            status, "http_server_error" if status >= 500 else "http_error"))


class Firefox(bridge.BrowserBridge):
    """Only explicit, approved actions connect to the ordinary local browser."""
    def __init__(self, runtime, *, allowed, approve):
        super().__init__(runtime, allowed)
        self.approve = approve
        self.session = None
        self.groups = {}
        self.group_file = None
        self.windows = {}
        self.transfers = {}
        self.page = (SCRIPT_DIR / "firefox/page.js").read_text().split("function researchPage", 1)[1]
        self.page = "function researchPage" + self.page
        self.file_script = (SCRIPT_DIR / "read_file.js").read_text()
        self.form = (SCRIPT_DIR / "work_form.js").read_text()

    @property
    def connected(self):
        return self.session is not None and not self.session.reader.done()

    def _disconnected(self, session):
        if self.session is not session:
            return
        self.windows.clear()
        self.transfers.clear()
        self.groups.clear()
        self.work_exports.clear()
        for context in list(session.contexts):
            session.forget_tab(context)

    async def close(self):
        await super().close()
        if self.session:
            await self.session.end()
            self.session = None

    async def _launch(self):
        # Separate unit: restarting the assistant must not kill the owner's browser.
        proc = await asyncio.create_subprocess_exec(
            "/usr/bin/systemd-run", "--user", "--quiet", "--collect",
            "/usr/bin/firefox", "--remote-debugging-port", "0",
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        if await proc.wait():
            raise Problem("launch_failed")

    async def _connect(self, current):
        from websockets.asyncio.client import connect
        async with self._opening:
            if self.connected:
                return
            if self.session:
                await self.session.end()
                self.session = None
            target = endpoint(profile())
            if target is False:
                raise Problem("ordinary_running")
            if not current() or not self.allowed():
                raise Problem("superseded")
            if not await self.approve("connect" if target else "launch", ""):
                raise Problem("declined")
            if not self.allowed() or not current() or target != endpoint(profile()):
                raise Problem("superseded")
            if not target:
                await self._launch()
                async with asyncio.timeout(25):
                    while not (target := endpoint(profile())):
                        await asyncio.sleep(.25)
            if not current() or not self.allowed():
                raise Problem("superseded")
            pid, port = target
            ws = await connect(f"ws://127.0.0.1:{port}/session", proxy=None, open_timeout=4, close_timeout=2,
                               max_size=13_000_000)
            session = Session(ws, self.allowed)
            try:
                hello = (await session.call("session.new", capabilities={}))["capabilities"]
                if (session.reader.done() or hello.get("moz:processID") != pid or hello.get("browserName") != "firefox" or
                        endpoint(profile()) != target or not current() or not self.allowed()):
                    raise Problem("superseded")
            except BaseException:
                await session.end()
                raise
            self.session = session
            session.reader.add_done_callback(lambda _: self._disconnected(session))
            self.groups.clear()
            directory = profile()
            digest = hashlib.sha256(os.fsencode(directory) + str(directory.stat().st_ino).encode()).hexdigest()
            self.group_file = config.STATE / ("firefox-containers-" + digest + ".json")
            self.windows.clear()
            self.transfers.clear()
            self.work_exports.clear()

    async def call(self, op, args, *, wait=True):
        if not isinstance(args, dict) or not isinstance(op, str):
            return bridge.failure("invalid", "Некорректная команда Firefox.")
        try:
            if op == "status":
                return {"ok": True, "result": {"connected": self.connected, "transport": "webdriver-bidi",
                    "busy": self.serial.locked(), "account_container_connected": self.connected,
                    "next": "Работай со своими вкладками." if self.connected else
                    "Действие connect спросит разрешение на подключение или запуск Firefox."}}
            if op in ("connect", "share"):
                current = args.get("_still_current", lambda: True)
                if not wait or not self.allowed() or not current():
                    raise Problem("paused")
                if op == "connect":
                    await self._connect(current)
                    return await self.call("status", {})
                if not self.connected:
                    raise Problem("connect_first")
                original = self.session
                async with self.serial:
                    if self.session is not original or not self.connected or not current() or not self.allowed():
                        raise Problem("superseded")
                    return {"ok": True, "result": await self._share(current)}
            if not self.connected and op not in ("work_account", "download_status"):
                raise Problem("connect_first")
            # Команда в очереди принадлежит ровно той сессии, для которой её выдали.
            if op not in ("work_account", "download_status"):
                original = self.session
                check = args.get("_still_current")
                args = {**args, "_still_current": lambda: self.session is original and self.connected
                        and (not callable(check) or check())}
            return await super().call(op, args, wait=wait)
        except Problem as err:
            return failure(str(err))
        except ImportError:
            return bridge.failure("missing_dependency", "Для WebDriver BiDi нужен пакет python-websockets.")
        except (OSError, ValueError, KeyError, configparser.Error, WebSocketException):
            return failure("unavailable")

    async def _share(self, current):
        # Show a local consent card for the exact document. Expose no personal tab handle.
        session = self.session
        visible = []
        for entry in await session.tree():
            if (entry["context"] in session.contexts or entry["userContext"] != "default"
                    or not bridge.url_host(entry["url"])):
                continue
            tab = Tab(entry["context"], "", url=urldefrag(entry["url"]).url)
            if await session.evaluate(tab, "() => document.visibilityState === 'visible'"):
                visible.append(tab)
        if len(visible) != 1:
            raise Problem("choose_tab")
        tab = visible[0]
        if self.session is not session or not self.connected or not current() or not self.allowed():
            raise Problem("superseded")
        if not await self.approve("share", tab.url):
            raise Problem("declined")
        if self.session is not session or not self.connected or not current() or not self.allowed():
            raise Problem("superseded")
        if not await session.evaluate(tab, "() => document.visibilityState === 'visible'"):
            raise Problem("document_changed")
        view = await session.evaluate(tab, self.page, "inspect", tab.url, {})
        if self.session is not session or not self.connected or not current() or not self.allowed():
            raise Problem("superseded")
        return bridge.bounded_read({"url": tab.url.partition("?")[0], "title": view["title"], "text": view["text"],
                                    "snippets": view.get("snippets", [])})

    async def _new(self, group="research", window=None, site=""):
        session = self.session
        reference = None
        if window is not None:
            reference = self.windows.get(window)
            if not reference:
                raise Problem("window_missing")
        if group not in self.groups:
            # Firefox keeps created containers in the profile. Reuse only those we recorded.
            known = (await session.call("browser.getUserContexts"))["userContexts"]
            ids = {row["userContext"] for row in known} - {"default"}
            try:
                saved = json.loads(self.group_file.read_text())
                if isinstance(saved, dict):
                    self.groups.update({key: value for key, value in saved.items()
                                        if isinstance(value, str) and value in ids})
            except (OSError, ValueError):
                pass
            if group not in self.groups:
                context = (await session.call("browser.createUserContext"))["userContext"]
                if not context or context == "default" or context in ids:
                    raise Problem("work_container_required")
                self.groups[group] = context
                tmp = self.group_file.with_suffix(".tmp")
                tmp.write_text(json.dumps(self.groups))
                tmp.chmod(0o600)
                tmp.replace(self.group_file)
        return await session.new(group, self.groups[group], reference, site)

    async def _go(self, tab, address):
        if tab.origin:
            if origin(address) != tab.origin:
                raise Problem("unsafe_target")
        elif reason := await bridge.public_url_error(address):
            raise Problem(reason)
        if not self.allowed():
            raise Problem("paused")
        tab.links.clear()
        tab.url = tab.realm = ""
        result = await self.session.call("browsingContext.navigate", context=tab.context,
                                         url=address, wait="interactive")
        check_http(tab.status)
        url = urldefrag(result["url"]).url
        if tab.origin:
            if origin(url) != tab.origin:
                raise Problem("document_changed")
        elif reason := await bridge.public_url_error(url):
            raise Problem(reason)
        tab.url = url

    async def _view(self, tab, args, viewport=False):
        end = asyncio.get_running_loop().time() + args.get("timeout_ms", 5000) / 1000
        while True:
            if not tab.url or not self.allowed():
                raise Problem("document_changed")
            data = await self.session.evaluate(tab, self.page, "inspect", tab.url, {"viewport": viewport})
            ready = (not data["waiting"] and args.get("wait_for", "") in data["text"]
                     and (not args.get("require_links") or data["links"]))
            if ready or asyncio.get_running_loop().time() >= end:
                break
            await asyncio.sleep(.25)
        tab.links.clear()
        links = []
        for row in data["links"]:
            if bridge.url_host(row["url"]):
                ref = uuid.uuid4().hex
                tab.links[ref] = row["url"]
                links.append({**row, "ref": ref})
        return {**data, "links": links, "url": tab.url, "tab": tab.key,
                "readiness": "ready" if ready else "partial", "document_revision": tab.revision}

    async def _work(self, args, preflight):
        site = args["origin"]
        if not args.get("local") and (reason := await bridge.public_url_error(site)):
            raise Problem(reason)
        key = "account-" + args["identity"]
        tab = next((t for t in self.session.tabs.values() if t.origin == site and
                    getattr(t, "account", None) == key), None)
        if not tab:
            tab = await self._new(key, site=site)
            tab.account = key
        step, paths = args["step"], args["paths"]
        target = args["url"] if step == "confirm" else site + paths[step]
        if origin(target) != site or urlsplit(target).path != paths[step]:
            raise Problem("unsafe_target")
        await self._go(tab, target)
        if step == "confirm":
            return {"state": "confirmation_visited"}
        if step == "resource":
            if urlsplit(tab.url).path != paths[step] or await self.session.evaluate(
                    tab, "() => !!document.querySelector('form input[type=password]')"):
                return {"state": "login_required"}
            view = await self.session.evaluate(tab, self.page, "inspect", tab.url, {})
            tab.resource = tab.url
            return {"state": "resource_open", "tab": tab.key,
                    "controls": [c for c in view["controls"] if c["kind"] == "download"]}
        if urlsplit(tab.url).path != paths[step] or not self.allowed():
            raise Problem("document_changed")
        destination = site + paths[step + "_submit"]
        tab.post = "" if preflight else destination
        try:
            return await self.session.evaluate(tab, self.form, tab.url, destination, preflight,
                                               args["address"], args["password"], args["identifier"])
        finally:
            tab.post = ""

    async def _file(self, args):
        tab = self.session.tabs.get(args.get("tab"))
        if "tab" in args and not tab:
            raise Problem("tab_missing")
        if not tab:
            tab = next((t for t in self.session.tabs.values() if getattr(t, "reuse", "") == "download"), None)
            if not tab:
                tab = await self._new()
                tab.reuse = "download"
            await self._go(tab, origin(args["url"]) + "/")
        if not tab.url or (tab.origin and (not args.get("selector") or getattr(tab, "resource", None) != tab.url)):
            raise Problem("unsafe_target")
        url = args.get("url")
        if not url:
            url = (await self.session.evaluate(tab, self.page, "download_target", tab.url, args))["url"]
        if not url.startswith("blob:"):
            if origin(url) != origin(tab.url) or (not tab.origin and await bridge.public_url_error(url)):
                raise Problem("unsafe_target")
        if not self.allowed():
            raise Problem("paused")
        result = await self.session.evaluate(tab, self.file_script, tab.url, url, bool(tab.origin), files.MAX_BYTES)
        data = base64.b64decode(result["encoded"], validate=True)
        if not 0 < len(data) <= files.MAX_BYTES:
            raise Problem("size")
        if len(self.transfers) >= 4:
            del self.transfers[next(iter(self.transfers))]
        self.transfers[args["transfer"]] = data
        return {"state": "ready"}

    async def _perform(self, op, args):
        session = self.session
        if op in ("work_account", "work_prepare"):
            return await self._work(args, op == "work_prepare")
        if op == "download":
            return await self._file(args)
        if op == "download_chunk":
            data = self.transfers.get(args["transfer"])
            if not data:
                raise Problem("transfer_lost")
            offset = args["offset"]
            return {"offset": offset, "size": len(data),
                    "data": base64.b64encode(data[offset:offset + files.CHUNK]).decode()}
        if op == "windows":
            rows = await session.tree()
            known = {}
            for row in rows:
                known.setdefault(row["clientWindow"], row["context"])
            self.windows = {i: ref for i, ref in enumerate(known.values(), 1)}
            return {"windows": [{"window": i} for i in self.windows]}
        if op in ("list", "read", "open") and session.tabs:
            await session.synchronize_tabs()
            for key in set(self.work_exports) - session.tabs.keys():
                self.work_exports.pop(key, None)
        if op == "list":
            return {"tabs": [{"tab": t.key, "url": t.url} for t in session.tabs.values() if not t.origin]}
        tab = session.tabs.get(args.get("tab"))
        if op in ("read", "open"):
            reuse = "study" if args.get("reuse") == "study" else "read" if op == "read" else ""
            tab = next((t for t in session.tabs.values() if reuse and not args.get("window")
                        and getattr(t, "reuse", "") == reuse), None) or await self._new(window=args.get("window"))
            tab.reuse = reuse
        if not tab or tab.origin:
            raise Problem("tab_missing")
        if op == "close":
            await session.call("browsingContext.close", context=tab.context)
            session.forget_tab(tab.context)
            self.work_exports.pop(tab.key, None)
            return {"closed": True}
        if op == "select":
            await session.call("browsingContext.activate", context=tab.context)
            return {"selected": True, "tab": tab.key}
        if op == "requests":
            return {"counts": tab.requests}
        if op in ("read", "open", "navigate", "follow"):
            url = tab.links.get(args["ref"]) if op == "follow" else args["url"]
            if not url:
                raise Problem("document_changed")
            await self._go(tab, url)
        elif not tab.url:
            raise Problem("document_changed")
        elif op in ("click", "fill", "search_site", "scroll"):
            result = await session.evaluate(tab, self.page, op, tab.url, args)
            if "navigate" in result:
                await self._go(tab, result["navigate"])
            elif op == "fill":
                return result
        elif op == "screenshot":
            if args.get("expected_url", tab.url) != tab.url or args.get("expected_revision", tab.revision) != tab.revision:
                raise Problem("document_changed")
            revision = tab.revision
            await session.evaluate(tab, self.page, "inspect", tab.url, {})
            image = await session.call("browsingContext.captureScreenshot", context=tab.context,
                                       format={"type": "image/jpeg", "quality": .65})
            if tab.revision != revision or not self.allowed():
                raise Problem("document_changed")
            if len(image["data"]) > 700000:
                raise Problem("screenshot_size")
            return {"mime_type": "image/jpeg", "data_base64": image["data"]}
        return await self._view(tab, args, op == "scroll")

    async def _send(self, op, args, timeout):
        try:
            if not self.connected or not self.allowed():
                raise Problem("unavailable")
            async with asyncio.timeout(50 if op == "download" else timeout):
                result = await self._perform(op, args)
            if not self.allowed():
                raise Problem("paused")
            return {"ok": True, "result": result}
        except Problem as err:
            return failure(str(err))
        except TimeoutError:
            return failure("timeout")
        except (ValueError, OSError, KeyError, TypeError, WebSocketException):
            return failure("browser_error")


def failure(code):
    return bridge.failure(code, bridge.FIREFOX_DIAGNOSTICS.get(code, bridge.FIREFOX_DIAGNOSTICS["browser_error"]))
