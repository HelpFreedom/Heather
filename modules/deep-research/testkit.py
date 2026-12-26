"""Заглушки для тестов: подставной claude в PATH, локальный http-сервер, временные папки."""

from __future__ import annotations

import http.server
import json
import os
import shutil
import sys
import tempfile
import threading
from pathlib import Path

from core import DEFAULTS, Store

FAKE_CLAUDE = r'''#!__PY__
import json, os, sys, time
d = os.environ["FAKE_CLAUDE_DIR"]
argv = sys.argv[1:]
prompt = sys.stdin.read()                      # 1.1.0: промпт приходит на вход, не аргументом
first = prompt.split("\n", 1)[0]
mode = {"ЭТАП: план": "plan", "ЭТАП: поиск": "search", "ЭТАП: сводка": "write",
        "ЭТАП: редактор": "edit"}.get(first.strip(), "other")
with open(os.path.join(d, "calls.jsonl"), "a") as f:
    f.write(json.dumps({"argv": argv, "cwd": os.getcwd(), "pid": os.getpid(), "mode": mode,
                        "prompt": prompt, "env": dict(os.environ)}) + "\n")
plan = json.load(open(os.path.join(d, "plan.json")))
seq = plan.get(mode) or [{"result": ""}]
cnt_file = os.path.join(d, mode + ".count")
n = int(open(cnt_file).read()) if os.path.exists(cnt_file) else 0
open(cnt_file, "w").write(str(n + 1))
r = seq[min(n, len(seq) - 1)]
if r.get("spawn_child"):
    import subprocess
    c = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    open(os.path.join(d, "child.pid"), "w").write(str(c.pid))
if r.get("sleep"):
    time.sleep(r["sleep"])
if r.get("stderr"):
    sys.stderr.write(r["stderr"])
if "stdout" in r:
    sys.stdout.write(r["stdout"])
else:
    sys.stdout.write(json.dumps({"type": "result", "subtype": r.get("subtype", "success"),
                                 "is_error": r.get("is_error", False), "result": r.get("result", ""),
                                 "num_turns": r.get("turns", 5), "total_cost_usd": r.get("cost", 0.5)}))
sys.exit(r.get("exit", 0))
'''


class FakeClaude:
    """Каталог bin/ с исполняемым claude; план ответов — plan.json, вызовы — calls.jsonl."""

    def __init__(self, root: Path):
        self.dir = root / "fake"
        self.bin = root / "bin"
        self.dir.mkdir()
        self.bin.mkdir()
        exe = self.bin / "claude"
        exe.write_text(FAKE_CLAUDE.replace("__PY__", sys.executable))
        exe.chmod(0o755)
        self.plan({})

    def plan(self, plan: dict) -> None:
        (self.dir / "plan.json").write_text(json.dumps(plan, ensure_ascii=False))
        for m in ("plan", "search", "write", "edit", "other"):
            (self.dir / f"{m}.count").unlink(missing_ok=True)

    def calls(self) -> list[dict]:
        p = self.dir / "calls.jsonl"
        return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []

    def env(self) -> dict:
        env = dict(os.environ)
        env["PATH"] = f"{self.bin}:{env.get('PATH', '/usr/bin:/bin')}"
        env["FAKE_CLAUDE_DIR"] = str(self.dir)
        return env


PAGE = ("<html><head><title>Совет директоров рекомендовал дивиденды</title>"
        "<script>var x = 'СКРИПТ-НЕ-ТЕКСТ';</script><style>.a{{}}</style></head><body>"
        "<nav>Меню сайта Главная Новости Контакты</nav>"
        "<article><h1>Совет директоров рекомендовал дивиденды</h1>"
        "<p>18 ноября 2026 года совет директоров компании рекомендовал выплатить дивиденды "
        "в размере 12,5 рубля на акцию по итогам девяти месяцев.</p>"
        "<p>{extra}</p><p>Дата закрытия реестра назначена на 9 декабря 2026 года. Решение "
        "должно утвердить собрание акционеров, которое пройдёт заочно.</p></article>"
        "<footer>Подвал сайта</footer></body></html>")


class _Handler(http.server.BaseHTTPRequestHandler):
    CODES = {"/ok": 200, "/ok2": 200, "/ok3": 200, "/gone404": 404, "/gone410": 410,
             "/forbidden": 403, "/limit": 429}
    search = {"results": [], "unresponsive_engines": []}     # что отдаёт «SearXNG» (/search)
    extra = "Абзац с подробностями для проверки цитат."

    def do_GET(self):  # noqa: N802
        path = self.path.split("?")[0]
        body, code, ctype = b"hello", self.CODES.get(path, 404), "text/plain"
        if path == "/search":
            body, code, ctype = json.dumps(type(self).search).encode(), 200, "application/json"
        elif path in ("/page", "/page2", "/page3"):
            body = PAGE.format(extra=type(self).extra).encode("utf-8")
            code, ctype = 200, "text/html; charset=utf-8"
        elif path == "/cp1251":
            body, code, ctype = PAGE.format(extra="кодировка").encode("cp1251"), 200, "text/html; charset=windows-1251"
        elif path == "/tiny":
            body, code, ctype = b"<html><body><p>\xd0\xbc\xd0\xb0\xd0\xbb\xd0\xbe</p></body></html>", 200, "text/html"
        elif path == "/file":
            body, code, ctype = b"%PDF-1.4 ...", 200, "application/pdf"
        elif path == "/slow":
            import time
            time.sleep(4)
            body, code, ctype = PAGE.format(extra="медленно").encode(), 200, "text/html"
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except OSError:
            pass

    def log_message(self, *a):
        pass


class LocalServer:
    def __init__(self):
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self.httpd.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.t = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.t.start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class RawServer:
    """TCP-сервер на 127.0.0.1: reply=None — принимает соединение и молчит (как медленный
    сайт или прокси, который не ответил на CONNECT); reply=b"…" — отвечает этим и закрывает."""

    def __init__(self, reply: bytes | None = None):
        import socket
        self.reply = reply
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        self.conns = []
        self.t = threading.Thread(target=self._serve, daemon=True)
        self.t.start()

    def _serve(self):
        while True:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            self.conns.append(c)
            if self.reply is not None:
                try:
                    c.recv(4096)
                    c.sendall(self.reply)
                except OSError:
                    pass

    def close(self):
        for c in self.conns:
            c.close()
        self.sock.close()


class Env:
    """Временная папка state и рабочий каталог claude внутри /tmp; конфиг без прокси."""

    def __init__(self):
        self.root = Path(tempfile.mkdtemp(prefix="deepres-test-", dir="/tmp"))
        self.state = self.root / "state"
        self.state.mkdir()
        self.fake = FakeClaude(self.root)
        self.cfg = dict(DEFAULTS)
        self.cfg.update({"proxy_http": "", "proxy_https": "", "searxng_url": "http://127.0.0.1:9",
                         "workdir": str(self.root / "claude-wd"), "link_check_timeout_sec": 3,
                         "timeout_deep_sec": 60, "timeout_quick_sec": 60, "timeout_edit_sec": 30,
                         "problems": []})
        self.now = 1_795_000_000.0

    def clock(self):
        return self.now

    def store(self) -> Store:
        return Store(self.state, clock=self.clock)

    def config_file(self) -> Path:
        p = self.root / "config.json"
        p.write_text(json.dumps({k: v for k, v in self.cfg.items() if k != "problems"}))
        return p

    def cleanup(self):
        shutil.rmtree(self.root, ignore_errors=True)


PAGE_TEXT = ("Совет директоров рекомендовал дивиденды\n18 ноября 2026 года совет директоров "
             "компании рекомендовал выплатить дивиденды в размере 12,5 рубля на акцию по итогам "
             "девяти месяцев.\nЭто цитата номер 0. Это цитата номер 1. Это цитата номер 2.\n"
             "Дата закрытия реестра назначена на 9 декабря 2026 года. " + "Подробности. " * 20)


def page(url: str, ok: bool = True, text: str = PAGE_TEXT, error: str = "не ответила вовремя") -> dict:
    """Страница, как её возвращает gather.fetch_pages."""
    return {"url": url, "ok": ok, "title": "Заголовок" if ok else "", "text": text if ok else "",
            "error": "" if ok else error, "route": "напрямую" if ok else "", "sec": 0.1}


def hit(url: str, title: str = "Заголовок", snippet: str = "отрывок из выдачи") -> dict:
    """Строка выдачи, как её возвращает gather.search_all."""
    return {"url": url, "title": title, "snippet": snippet, "via": "searxng", "hits": 1, "rank": 0}


def research_answer(urls: list[str], brief_extra: str = "", conf: str = "средняя") -> str:
    quotes = "\n".join(f"[18.11.2026] {u} — «это цитата номер {i}» — первоисточник"
                       for i, u in enumerate(urls))
    links = "\n".join(f"- {u}" for u in urls)
    return (f"NOTES:\nвопрос: дивиденды; читала {len(urls)} страниц\n"
            f"ЦИТАТЫ:\n{quotes}\n"
            "BRIEF:\nВЫВОД: совет директоров рекомендовал дивиденды.\nФАКТЫ:\n"
            "- 18.11.2026 рекомендация (сайт компании)\n"
            f"{brief_extra}ЧЕГО НЕ ХВАТАЕТ: даты отсечки.\nУВЕРЕННОСТЬ: {conf} — один первоисточник.\n"
            f"ССЫЛКИ:\n{links}")


def edit_answer(brief: str) -> str:
    return "ПРАВКИ:\nнет\nBRIEF:\n" + brief
