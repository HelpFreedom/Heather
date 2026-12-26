import json
import unittest
from unittest import mock

import browser_reader


URL = "https://docs.python.org/3/library/asyncio.html"
TEXT = "Настройка цикла событий описывает условия выполнения задач. " * 6


class BrowserReaderTest(unittest.TestCase):
    def test_rejects_private_credentials_files_and_video_before_ipc(self):
        urls = ("http://127.0.0.1:8080/article", "https://user:pass@example.org/article",
                "https://example.org:8443/a", "https://example.org/report.pdf",
                "https://www.youtube.com/watch?v=aBcDeFgH123")
        with mock.patch.object(browser_reader, "_request") as request:
            for url in urls:
                with self.subTest(url=url):
                    self.assertEqual(browser_reader.read(url, 9), (None, "ineligible"))
        request.assert_not_called()

    def test_sends_only_read_request_and_uses_final_source(self):
        final = "https://docs.python.org/3/library/asyncio-runner.html"
        wire = json.dumps({"ok": True, "result": {"url": final, "text": TEXT, "title": "Runner"}}).encode() + b"\n"
        conn = mock.MagicMock()
        conn.__enter__.return_value = conn
        conn.recv.side_effect = [wire[:20], wire[20:]]
        with (mock.patch.object(browser_reader.socket, "socket", return_value=conn),
              mock.patch.object(browser_reader.time, "monotonic", return_value=42.0)):
            page, status = browser_reader.read(URL, 15)
        args = json.loads(conn.sendall.call_args.args[0])
        self.assertEqual(args, {"op": "read", "args": {"url": URL, "timeout_ms": 10500}})
        self.assertEqual((status, page["url"], page["requested_url"], page["text"]), ("ok", final, URL, TEXT))

    def test_distinguishes_timeout_and_bridge_denial(self):
        with mock.patch.object(browser_reader, "_request", side_effect=TimeoutError):
            self.assertEqual(browser_reader.read(URL, 5), (None, "timeout"))
        with mock.patch.object(browser_reader, "_request", return_value={
                "ok": False, "error": {"code": "not_approved", "message": "данные не для журнала"}}):
            self.assertEqual(browser_reader.read(URL, 5), (None, "not_approved"))

    def test_certificate_failure_is_reported_without_returning_page_content(self):
        with mock.patch.object(browser_reader, "_request", return_value={
                "ok": False, "error": {"code": "certificate_error"}, "result": {"url": URL, "text": TEXT}}):
            self.assertEqual(browser_reader.read(URL, 9), (None, "certificate_error"))

    def test_cache_metadata_is_optional_and_validated(self):
        public = {"fresh_for": 900, "requires_revalidation": False}
        for policy, expected in ((None, None), (public, public),
                                 ({**public, "fresh_for": True}, None), ({**public, "fresh_for": 86401}, None),
                                 ({**public, "unknown": "do not forward"}, public)):
            with self.subTest(policy=policy), mock.patch.object(browser_reader, "_request", return_value={
                    "ok": True, "result": {"url": URL, "text": TEXT, "cache_policy": policy}}):
                page, status = browser_reader.read(URL, 9)
                self.assertEqual(status, "ok")
                self.assertEqual(page.get("cache_policy"), expected)

    def test_waits_for_a_previous_firefox_read_without_skipping_the_next_page(self):
        busy = {"ok": False, "error": {"code": "busy"}}
        content = {"ok": True, "result": {"url": URL, "text": TEXT}}
        with (mock.patch.object(browser_reader, "_request", side_effect=[busy, content]) as wire,
              mock.patch.object(browser_reader.time, "sleep") as pause):
            page, status = browser_reader.read(URL, 9)
        self.assertEqual((status, page["url"]), ("ok", URL))
        self.assertEqual([call.args[0] for call in wire.call_args_list], [URL, URL])
        pause.assert_called_once_with(browser_reader.BUSY_POLL)

    def test_rejects_internal_redirect_and_access_challenge(self):
        outcomes = (("http://localhost/private", TEXT),
                    (URL, "Verify that you are human. " * 12))
        for final, text in outcomes:
            with self.subTest(final=final), mock.patch.object(browser_reader, "_request", return_value={
                    "ok": True, "result": {"url": final, "text": text}}):
                self.assertEqual(browser_reader.read(URL, 9), (None, "blocked"))
