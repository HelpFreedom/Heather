"""Validate data before and after a browser operation."""

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from heather import browser_bridge as browser
from tests.fakecore import make_core


class BrowserBridgeTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.allowed = True
        self.bridge = browser.BrowserBridge(self.root, allowed=lambda: self.allowed)
        await self.bridge.start()
        self.addAsyncCleanup(self.bridge.close)

    def connect(self, reply):
        self.enterContext(patch.object(browser.BrowserBridge, "connected", True))
        self.enterContext(patch.object(browser, "public_url_error", AsyncMock(return_value="")))
        self.bridge._send = AsyncMock(return_value=reply)

    async def ipc(self, op, args=None):
        rx, tx = await asyncio.open_unix_connection(self.root / browser.READ_SOCKET)
        try:
            tx.write(browser.packet({"op": op, "args": args or {}}))
            await tx.drain()
            return json.loads(await asyncio.wait_for(rx.readline(), 2))
        finally:
            tx.close()
            await tx.wait_closed()

    async def test_read_channel_only_returns_bounded_data(self):
        data = {"url": "https://example.org/", "text": "A" * 30000, "password": "irrelevant"}
        self.connect({"ok": True, "result": data})
        reply = await self.ipc("read", {"url": data["url"], "window": 3})
        self.assertEqual(len(reply["result"]["text"]), 24000)
        self.assertNotIn("password", reply["result"])
        self.assertNotIn("window", self.bridge._send.await_args.args[1])

    async def test_chat_search_in_the_selected_window(self):
        self.connect({"ok": True, "result": {"url": "https://example.org/", "text": "Кратеры", "tab": "public"}})
        core = make_core(firefox=self.bridge)
        async with core.turn_lock:
            response = await core.tool("chat", "firefox", {"action": "search", "query": "рельеф Луны", "window": 7})
            self.assertEqual(response["result"]["text"], "Кратеры")
            op, params, timeout = self.bridge._send.await_args.args
            self.assertEqual((op, params["window"]), ("read", 7))
            from urllib.parse import parse_qs, urlsplit
            self.assertEqual(parse_qs(urlsplit(params["url"]).query)["q"], ["рельеф Луны"])
            for window in (True, -1, "7", 2**31):
                reply = await self.bridge.call("open", {"window": window, "url": "https://example.org/"})
                self.assertEqual(browser.status_of(reply), "invalid")
            self.assertFalse((await self.bridge.call("search", {"query": "password qwerty"}))["ok"])

    async def test_read_peer_cannot_click_or_operate_a_tab(self):
        self.assertEqual(browser.status_of(await self.ipc("click", {"tab": "tab", "selector": "a"})), "forbidden")
        self.assertEqual(browser.status_of(await self.ipc("inspect", {"tab": "tab"})), "forbidden")
        self.assertEqual(browser.status_of(await self.ipc("scroll", {"tab": "tab"})), "forbidden")
        self.assertEqual(browser.status_of(await self.ipc("follow", {"tab": "tab", "ref": "ref"})), "forbidden")
        self.assertFalse((await self.ipc("status"))["result"]["connected"])

    async def test_partial_read_is_not_available_as_research_evidence(self):
        response = {"ok": True, "result": {"url": "https://example.org", "text": "Loading", "readiness": "partial"}}
        with patch.object(self.bridge, "call", new=AsyncMock(return_value=response)):
            reply = await self.ipc("read", {"url": "https://example.org"})
        self.assertEqual(browser.status_of(reply), "timeout")

    async def test_scroll_rejects_unbounded_arguments(self):
        self.connect({"ok": True, "result": {"url": "https://example.org/"}})
        for op, extra in (("scroll", {"delta_y": 1801}), ("inspect", {"wait_for": "\nsecret"})):
            self.assertEqual(browser.status_of(await self.bridge.call(op, {"tab": "t", **extra})), "invalid")
        await self.bridge.call("scroll", {"tab": "t", "delta_y": -500, "script": "ignored"})
        self.assertEqual(self.bridge._send.await_args.args[1], {"tab": "t", "delta_y": -500, "timeout_ms": 5000})

    async def test_blocked_screen_or_local_target_do_not_reach_firefox(self):
        self.enterContext(patch.object(browser.BrowserBridge, "connected", True))
        self.bridge._send = AsyncMock()
        self.allowed = False
        self.assertEqual(browser.status_of(await self.ipc("read", {"url": "https://example.org/"})), "paused")
        self.allowed = True
        self.assertEqual(browser.status_of(await self.ipc("read", {"url": "http://127.0.0.1/"})), "non_public")
        self.bridge._send.assert_not_awaited()

    async def test_address_check_separates_sensitive_url_private_ip_and_unconfirmed_dns(self):
        from socket import gaierror
        loop = asyncio.get_running_loop()
        with patch.object(loop, "getaddrinfo", new_callable=AsyncMock) as resolve:
            self.assertEqual(await browser.public_url_error("https://example.org/?access_token=secret"), "document_blocked")
            self.assertEqual(await browser.public_url_error("https://localhost/view"), "non_public")
            resolve.assert_not_awaited()
            resolve.side_effect = gaierror()
            self.assertEqual(await browser.public_url_error("https://example.org/view"), "dns_unverified")
            resolve.side_effect = None
            resolve.return_value = [(None, None, None, None, ("192.168.10.2", 0))]
            self.assertEqual(await browser.public_url_error("https://example.org/view"), "non_public")

    async def test_read_only_reports_known_diagnostics(self):
        self.connect(browser.failure("http_rate_limited", "untrusted-secret"))
        result = await self.ipc("read", {"url": "https://example.org/"})
        self.assertEqual(result["error"]["code"], "http_rate_limited")
        self.assertIn("429", result["error"]["message"])
        self.assertNotIn("untrusted", str(result))

    def test_public_url_policy_rejects_internal_hosts_ports_and_session_parameters(self):
        for url in ("file:///etc/passwd", "http://local.home/", "http://10.0.0.2/", "http://[::1]/",
                    "https://public.example:8443/", "https://owner@public.example/",
                    "https://public.example/?access_token=value", "https://public.example\\@backup.example/"):
            self.assertEqual(browser.url_host(url), "", url)
        self.assertEqual(browser.url_host("https://public.example/articles?q=read"), "public.example")


class FirefoxToolTest(unittest.IsolatedAsyncioTestCase):
    async def test_supported_click_and_fill_need_no_permission_card(self):
        core = make_core()
        core.firefox = AsyncMock()
        core.firefox.call.return_value = {"ok": True, "result": {}}
        for op, args in (("click", {"tab": "tab", "selector": "#details > summary"}),
                         ("fill", {"tab": "tab", "selector": "#search", "text": "публичная справка"})):
            data = {"action": op, **args}
            async with core.turn_lock:
                permission = await core.permission("chat", {"tool_name": "mcp__heather__firefox", "input": data})
                reply = await core.tool("chat", "firefox", data)
            self.assertEqual(json.loads(permission), {"behavior": "allow", "updatedInput": data})
            self.assertTrue(reply["ok"])
            core.firefox.call.assert_awaited_with(op, data)
        self.assertEqual(core.cards, {})
