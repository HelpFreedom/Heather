"""Поиск и извлечение источников для заданной темы."""

from __future__ import annotations

import concurrent.futures
import gzip
import html
import io
import ipaddress
import json
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from html.parser import HTMLParser

from moex_tls import MoexRedirect, MoexHTTPSHandler, is_moex_origin
from page_cache import cache_policy

UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/128.0 Safari/537.36")
SEARCH_TIMEOUT = 300.0        # один запрос к SearXNG и верхний предел этапа
PAGE_MAX_BYTES = 800_000
PAGE_TEXT_MAX = 9000          # знаков одной страницы в материале
SNIPPET_MAX = 300
RESULTS_MAX = 40              # строк выдачи в материале
PER_HOST = 2                  # страниц с одного сайта
MIN_RESULTS = 5               # достаточно адресов, чтобы не повторять запасной поиск

# первоисточники и крупные издания: их страницы читаем первыми
PRIMARY = ("e-disclosure.ru", "cbr.ru", "moex.com", "disclosure.1prime.ru", "nalog.gov.ru",
           "government.ru", "kremlin.ru", "minfin.gov.ru", "sec.gov")
MEDIA = ("interfax.ru", "rbc.ru", "kommersant.ru", "vedomosti.ru", "tass.ru", "1prime.ru",
         "reuters.com", "bloomberg.com", "ria.ru", "finmarket.ru", "forbes.ru")
SKIP_HOSTS = ("youtube.com", "youtu.be", "vk.com", "t.me", "ok.ru", "rutube.ru", "dzen.ru",
              "facebook.com", "instagram.com", "x.com", "twitter.com", "tiktok.com",
              "google.", "bing.com", "duckduckgo.com", "yandex.", "ya.ru", "yahoo.com", "searx",
              "startpage.com")
SKIP_EXT = (".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".zip", ".rar", ".jpg",
            ".jpeg", ".png", ".gif", ".mp4", ".mp3")
RU_TLDS = (".ru", ".su", ".xn--p1ai", ".рф", ".by", ".kz")
_ACCESS_CHALLENGE = re.compile(
    r"verify (?:that )?you are human|checking your browser|attention required|"
    r"complete (?:the )?captcha|enable (?:javascript and )?cookies to continue|"
    r"подтвердите,? что вы (?:человек|не робот)|проверка браузера|войдите,? чтобы продолжить|"
    r"sign in to (?:continue|view)|log in to (?:continue|view)", re.I)
_CHALLENGE_MARKUP = re.compile(r"cf-chl-|/cdn-cgi/challenge-platform/|g-recaptcha|hcaptcha|cf-turnstile", re.I)
_DYNAMIC_SHELL = re.compile(
    r"enable javascript|javascript is required|turn on javascript|"
    r"включите javascript|требуется javascript", re.I)


# ====================================================================== адреса
def host_of(url: str) -> str:
    try:
        return (urllib.parse.urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def norm_url(u: str) -> str:
    try:
        p = urllib.parse.urlsplit(u)
    except ValueError:
        return u
    return urllib.parse.urlunsplit((p.scheme.lower(), p.netloc.lower(), p.path.rstrip("/"),
                                    p.query, ""))


def is_private_host(host: str) -> bool:
    """Локальные и внутренние адреса не читаем: их могла подсунуть чужая страница."""
    if not host or host == "localhost" or host.endswith((".localhost", ".local", ".internal", ".lan")):
        return True
    try:
        ip = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return "." not in host
    return not ip.is_global


def _in(host: str, names) -> bool:
    """host — один из names: "rbc.ru" — сам сайт и его поддомены; "google." — любой домен
    google.*; слово без точки ("searx") — встречается в имени."""
    for n in names:
        if n.endswith("."):
            if ("." + host).find("." + n) >= 0:
                return True
        elif "." not in n:
            if n in host:
                return True
        elif host == n or host.endswith("." + n):
            return True
    return False


def readable(url: str, allow_private: bool = False) -> bool:
    """Страницу стоит пробовать читать: http(s), внешний адрес, не поисковик, не видео, не файл."""
    try:
        p = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    host = (p.hostname or "").lower()
    if p.scheme not in ("http", "https") or not host:
        return False
    if is_private_host(host) and not allow_private:
        return False
    if _in(host, SKIP_HOSTS):
        return False
    return not p.path.lower().endswith(SKIP_EXT)


class _PublicRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urlsplit(newurl)
        if target.scheme not in ("http", "https") or is_private_host(target.hostname or ""):
            fp.close()
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def make_opener(proxies: dict | None = None, url: str = "", *, allow_private: bool = False):
    handlers = [urllib.request.ProxyHandler(proxies or {})]
    if is_moex_origin(url):
        handlers.extend((MoexHTTPSHandler(), MoexRedirect()))
    elif url and not allow_private:
        handlers.append(_PublicRedirect())
    return urllib.request.build_opener(*handlers)


def network_error(exc: Exception) -> str:
    reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    if isinstance(reason, ssl.SSLError):
        return type(reason).__name__
    if isinstance(reason, TimeoutError) or "timed out" in str(reason).lower():
        return "не ответила вовремя"
    return type(exc).__name__


def stems(text: str, limit: int = 12) -> list[str]:
    """Начала значимых слов запроса — чтобы найти нужные куски длинной страницы."""
    out = []
    for w in re.findall(r"[\w\-]{4,}", (text or "").lower().replace("ё", "е")):
        s = w[:-1] if len(w) <= 5 else w[:-2]
        if s not in out and not s.isdigit():
            out.append(s)
    return out[:limit]


# ====================================================================== поиск
def _get(url: str, opener, timeout: float, max_bytes: int = PAGE_MAX_BYTES,
         headers: dict | None = None, *, page_policy: dict | None = None) -> tuple[bytes, str, str]:
    """→ (тело, content-type, конечный адрес). Проверяем срок между чтениями."""
    req = urllib.request.Request(url, headers={
        "User-Agent": UA, "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.5",
        "Accept-Language": "ru,en;q=0.8", "Accept-Encoding": "gzip, deflate", **(headers or {})})
    end = time.monotonic() + timeout
    with opener.open(req, timeout=timeout) as r:
        chunks, size = [], 0
        while size < max_bytes:
            if time.monotonic() > end:
                raise TimeoutError("страница отвечает слишком медленно")
            chunk = r.read1(min(65536, max_bytes - size))
            if time.monotonic() > end:
                raise TimeoutError("страница отвечает слишком медленно")
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
        body = b"".join(chunks)
        enc = (r.headers.get("Content-Encoding") or "").lower()
        decoded = True
        try:
            if enc == "gzip":
                body = gzip.GzipFile(fileobj=io.BytesIO(body)).read(max_bytes * 6)
            elif enc == "deflate":
                body = zlib.decompressobj(-zlib.MAX_WBITS).decompress(body, max_bytes * 6)
        except (OSError, EOFError, zlib.error):
            decoded = False
        final = r.geturl()
        if (page_policy is not None and decoded and r.status == 200 and size < max_bytes and len(body) < max_bytes * 6
                and final == url and final.startswith("https://")):
            found_policy = cache_policy(r.headers, authenticated=req.has_header("Authorization") or req.has_header("Cookie"))
            if found_policy:
                page_policy.update(found_policy)
        return body, r.headers.get("Content-Type") or "", final


def search_searxng(query: str, base: str, timeout: float = SEARCH_TIMEOUT) -> tuple[list[dict], str]:
    """SearXNG хозяина. → (выдача, заметка о сбое или "")."""
    url = base.rstrip("/") + "/search?" + urllib.parse.urlencode(
        {"q": query, "format": "json", "language": "ru"})
    try:
        body, _, _ = _get(url, make_opener(), timeout, 2_000_000)
        data = json.loads(body.decode("utf-8", "replace"))
        if not isinstance(data, dict):
            return [], "SearXNG: неожиданный формат ответа"
    except urllib.error.HTTPError as e:
        e.close()
        return [], f"SearXNG: HTTP {e.code}"
    except Exception as e:  # noqa: BLE001 — любой сбой поисковика: пробуем следующий
        why = network_error(e)
        return [], f"SearXNG: {'таймаут запроса' if why == 'не ответила вовремя' else why}"
    out = []
    for r in data.get("results") or []:
        if isinstance(r, dict) and isinstance(r.get("url"), str):
            out.append({"url": r["url"], "title": _clean(r.get("title"), 200),
                        "snippet": _clean(r.get("content"), SNIPPET_MAX), "via": "searxng"})
    dead = []
    for failure in (data.get("unresponsive_engines") or []):
        if isinstance(failure, list) and failure:
            name = _clean(failure[0], 40)
            cause = _clean(failure[1], 60) if len(failure) > 1 else ""
            dead.append(f"{name} ({cause})" if cause else name)
    if dead:
        return out, f"SearXNG: не ответили движки {', '.join(dead[:8])}"
    return out, "" if out else "SearXNG: пустая выдача"


def search_all(queries: list[str], cfg: dict, deadline: float) -> tuple[list[dict], list[str]]:
    """Все запросы по SearXNG параллельно.
    → (уникальная выдача с полем hits — в скольких запросах встретилась, заметки о сбоях).
    Пусто — research.py попробует запасной поиск (WebSearch claude)."""
    if not queries:
        return [], []
    left = min(SEARCH_TIMEOUT, deadline - time.monotonic())
    if left <= 0:
        return [], ["SearXNG: на этап не осталось времени"]
    notes: list[str] = []
    found: dict[str, dict] = {}
    stop = time.monotonic() + left
    base = cfg.get("searxng_url") or ""

    def search(query):
        remaining = stop - time.monotonic()
        if remaining <= 0:
            return [], "SearXNG: истекло время этапа"
        return search_searxng(query, base, remaining)

    ex = concurrent.futures.ThreadPoolExecutor(max_workers=min(6, len(queries)))
    try:
        futures = [ex.submit(search, q) for q in queries]
        for future in concurrent.futures.as_completed(futures, timeout=max(0, stop - time.monotonic())):
            try:
                results, note = future.result()
            except Exception as e:  # noqa: BLE001
                results, note = [], f"SearXNG: {type(e).__name__}"
            if note and note not in notes:
                notes.append(note)
            for rank, r in enumerate(results):
                key = norm_url(r["url"])
                item = found.setdefault(key, {**r, "hits": 0, "rank": rank})
                item["hits"] += 1
                item["rank"] = min(item["rank"], rank)
    except TimeoutError:
        notes.append("SearXNG: часть запросов не ответила до срока этапа")
    finally:
        ex.shutdown(wait=False, cancel_futures=True)
    return list(found.values()), notes


def rank(results: list[dict], want_hosts: list[str] | None = None,
         *, browser_urls: set[str] | None = None) -> list[dict]:
    """Порядок чтения: сайты из плана и первоисточники вперёд, потом издания, потом по выдаче."""
    want = [w.lower().removeprefix("www.") for w in (want_hosts or []) if w]

    def score(r: dict) -> float:
        h = host_of(r["url"]).removeprefix("www.")
        s = 1.0 / (1 + r.get("rank", 0)) + 0.4 * (r.get("hits", 1) - 1)
        if any(h == w or h.endswith("." + w) for w in want):
            s += 1.5
        if _in(h, PRIMARY):
            s += 1.2
        elif _in(h, MEDIA):
            s += 0.6
        if r.get("via") == "youtube-study":
            s *= 1 + r["priority_bonus_pct"] / 100
        elif browser_urls and norm_url(r["url"]) in browser_urls:
            s *= 1.05
        return s
    return sorted(results, key=score, reverse=True)


def pick_pages(results: list[dict], n: int, allow_private: bool = False,
               seen: set | None = None) -> list[str]:
    """Первые n читаемых адресов, не больше PER_HOST с одного сайта, без уже прочитанных."""
    seen = seen if seen is not None else set()
    per: dict[str, int] = {}
    out = []
    for r in results:
        u = r["url"]
        key, h = norm_url(u), host_of(u)
        if key in seen or not readable(u, allow_private) or per.get(h, 0) >= PER_HOST:
            continue
        per[h] = per.get(h, 0) + 1
        seen.add(key)
        out.append(u)
        if len(out) >= n:
            break
    return out


# ====================================================================== страницы
class _Text(HTMLParser):
    SKIP = {"script", "style", "noscript", "svg", "nav", "footer", "form", "iframe", "button",
            "select", "template", "head"}
    BLOCK = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "section",
             "article", "table", "ul", "ol", "blockquote", "td", "th", "dt", "dd"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skip = 0
        self.title = ""
        self._in_title = False

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skip += 1
        if tag == "title":
            self._in_title = True
        if tag in self.BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self.SKIP and self.skip:
            self.skip -= 1
        if tag == "title":
            self._in_title = False
        if tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        elif not self.skip:
            self.parts.append(data)


def html_to_text(raw: str) -> tuple[str, str]:
    """→ (заголовок, текст без разметки, меню и скриптов; по строке на абзац)."""
    p = _Text()
    try:
        p.feed(raw)
        p.close()
    except Exception:  # noqa: BLE001 — битая разметка: что разобралось, то и берём
        pass
    lines, prev = [], None
    for ln in "".join(p.parts).splitlines():
        ln = re.sub(r"[ \t\xa0]+", " ", ln).strip()
        if len(ln) < 2 or ln == prev:
            continue
        lines.append(ln)
        prev = ln
    return _clean(p.title, 200), "\n".join(lines)


def decode(body: bytes, ctype: str) -> str:
    m = re.search(r"charset=([\w\-]+)", ctype or "", re.I) or \
        re.search(rb'<meta[^>]+charset=["\']?([\w\-]+)', body[:4000], re.I)
    names = []
    if m:
        g = m.group(1)
        names.append(g.decode("ascii", "replace") if isinstance(g, bytes) else g)
    for enc in names + ["utf-8", "cp1251"]:
        try:
            return body.decode(enc)
        except (LookupError, UnicodeDecodeError):
            continue
    return body.decode("utf-8", "replace")


def excerpt(text: str, keys: list[str], limit: int = PAGE_TEXT_MAX) -> str:
    """Длинная страница — абзацы со словами запроса и их соседи, в порядке страницы."""
    if len(text) <= limit:
        return text
    lines = text.split("\n")
    low = [ln.lower().replace("ё", "е") for ln in lines]
    hits = [i for i, ln in enumerate(low) if any(k in ln for k in keys)]
    if not hits:
        return text[:limit].rsplit("\n", 1)[0] + "\n[…страница обрезана…]"
    order = sorted(hits, key=lambda i: -sum(k in low[i] for k in keys))
    take: set[int] = set()
    size = 0
    for i in order:
        for j in (i - 1, i, i + 1):
            if 0 <= j < len(lines) and j not in take and size + len(lines[j]) + 1 <= limit:
                take.add(j)
                size += len(lines[j]) + 1
        if size >= limit * 0.95:
            break
    out, prev = [], -1
    for i in sorted(take):
        if prev >= 0 and i != prev + 1:
            out.append("[…]")
        out.append(lines[i])
        prev = i
    return "\n".join(out)


def access_challenge(title: str, text: str) -> bool:
    compact = " ".join(f"{title} {text}".split())
    return len(compact) < 1200 and bool(_ACCESS_CHALLENGE.search(compact))


def _iss_text(raw: str) -> str:
    try:
        document = json.loads(raw)
    except (ValueError, RecursionError):
        return ""
    if not isinstance(document, dict):
        return ""
    lines = []
    for name, table in document.items():
        if not isinstance(table, dict) or not re.fullmatch(r"[A-Za-z0-9_]{1,46}", name):
            continue
        keys, rows = table.get("columns"), table.get("data")
        if (not isinstance(keys, list) or not 1 <= len(keys) <= 120 or not isinstance(rows, list)
                or not all(isinstance(key, str) and re.fullmatch(r"[A-Za-z0-9_.]{1,64}", key) for key in keys)):
            continue
        for row in rows[:60]:
            if not isinstance(row, list) or len(row) != len(keys):
                continue
            values = [f"{key}={json.dumps(value, ensure_ascii=False)[:200]}" for key, value in zip(keys, row)
                      if type(value) in (str, float, int, bool)]
            if values:
                lines.append(f"{name} | " + " | ".join(values))
            if len(lines) >= 100:
                return "\n".join(lines)[:PAGE_MAX_BYTES]
    return "\n".join(lines)[:PAGE_MAX_BYTES]


def fetch_page(url: str, cfg: dict, timeout: float, allow_private: bool = False) -> dict:
    """Одна страница. → {url, ok, title, text (полный), error, sec, route}."""
    t0 = time.monotonic()
    out = {"url": url, "ok": False, "title": "", "text": "", "error": "", "route": ""}
    if not readable(url, allow_private):
        out["error"] = "не читаю такие адреса"
        return out
    proxy = cfg.get("proxy_https") or ""
    direct_first = host_of(url).endswith(RU_TLDS) or not proxy
    routes = [("напрямую", ""), ("через прокси", proxy)] if direct_first else \
             [("через прокси", proxy), ("напрямую", "")]
    if not proxy:
        routes = [("напрямую", "")]
    errors = []
    browser_reason = ""
    browser_blocked = False
    network_failed = False
    for name, px in routes:
        left = timeout - (time.monotonic() - t0)
        if left < 1.5:
            break
        # первой попытке — не всё время: если сайт молчит, останется на второй путь
        share = left if len(errors) or len(routes) == 1 else max(2.0, left * 0.6)
        policy = {} if not allow_private else None
        fetched_at = time.time()
        try:
            proxies = {"http": px, "https": px} if px else {}
            body, ctype, final = _get(url, make_opener(proxies, url, allow_private=allow_private), share, page_policy=policy)
        except urllib.error.HTTPError as e:
            errors.append(f"{name}: отказ {e.code}")
            browser_blocked |= e.code in (401, 403, 404, 407, 410, 429, 451)
            e.close()
            continue
        except Exception as e:  # noqa: BLE001 — таймаут, обрыв, TLS: пробуем другой путь
            errors.append(f"{name}: {network_error(e)}")
            network_failed = True
            continue
        if not readable(final, allow_private):
            errors.append(f"{name}: перенаправила на нечитаемый адрес")
            browser_blocked = True
            continue
        low = ctype.lower()
        is_iss = (is_moex_origin(final) and host_of(final) == "iss.moex.com"
                  and urllib.parse.urlsplit(final).path.startswith("/iss/")
                  and low.partition(";")[0].strip() == "application/json")
        if low and not is_iss and not any(t in low for t in ("html", "text/plain", "xml")):
            errors.append(f"{name}: это не страница ({_clean(ctype, 40)})")
            browser_blocked = True
            break
        raw = decode(body, ctype)
        if is_iss:
            title, text = "Официальные данные Мосбиржи ISS", _iss_text(raw)
            if not text:
                errors.append(f"{name}: таблицы ISS пусты или формат ответа неизвестен")
                continue
        else:
            title, text = html_to_text(raw) if "<" in raw[:3000] else ("", raw)
        short = " ".join(f"{title} {text}".split())
        if access_challenge(title, text) or (len(short) < 1200 and _CHALLENGE_MARKUP.search(raw)):
            browser_blocked = True
            errors.append(f"{name}: сайт требует проверку доступа")
            continue
        dynamic_shell = len(short) < 600 and bool(_DYNAMIC_SHELL.search(short))
        if len(text) < 200 and not is_iss:
            browser_reason = "dynamic" if dynamic_shell or "<script" in raw.lower() else "empty_text"
            errors.append(f"{name}: текста почти нет (страница собирается скриптами или закрыта)")
            continue
        out.update(ok=True, title=title, text=text, route=name, fetched_at=fetched_at)
        browser_reason = "dynamic" if dynamic_shell else ""
        if policy and not browser_reason:
            out["cache_policy"] = policy
        break
    out["error"] = "" if out["ok"] else "; ".join(errors) or "не успела"
    if not out["ok"] and network_failed and not browser_reason:
        browser_reason = "network"
    if browser_reason and not browser_blocked:
        out["browser_reason"] = browser_reason
    out["sec"] = round(time.monotonic() - t0, 1)
    return out


def fetch_pages(urls: list[str], cfg: dict, deadline: float, per_page: float = 12.0,
                allow_private: bool = False) -> list[dict]:
    """Страницы параллельно. Не успевшие к сроку — «не успела ответить»; ждать их не будем."""
    if not urls:
        return []
    ex = concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(urls)))
    futs = {u: ex.submit(fetch_page, u, cfg, per_page, allow_private) for u in urls}
    concurrent.futures.wait(futs.values(), timeout=max(1.0, deadline - time.monotonic()))
    out = []
    for u in urls:
        f = futs[u]
        if f.done():
            try:
                out.append(f.result())
                continue
            except Exception as e:  # noqa: BLE001
                out.append({"url": u, "ok": False, "title": "", "text": "",
                            "error": type(e).__name__, "route": "", "sec": 0})
                continue
        out.append({"url": u, "ok": False, "title": "", "text": "", "route": "",
                    "error": "не успела ответить", "sec": round(per_page, 1), "browser_reason": "network"})
    ex.shutdown(wait=False, cancel_futures=True)
    return out


# ====================================================================== мелочи
def _strip_tags(s: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", s or ""))


def _clean(s, limit: int) -> str:
    s = re.sub(r"\s+", " ", str(s or "")).strip()
    return s if len(s) <= limit else s[:limit - 1].rstrip() + "…"
