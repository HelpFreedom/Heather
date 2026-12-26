"""Read a public dataset and process its bytes in a networkless local sandbox."""

from __future__ import annotations

import asyncio
import http.client
import importlib.util
import ipaddress
import os
import re
import shlex
import signal
import socket
import ssl
import sys
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlsplit

from . import browser_bridge, config, study_dataset, study_sources, study_video

BWRAP = Path("/usr/bin/bwrap")
JQ = Path("/usr/bin/jq")
PRLIMIT = Path("/usr/bin/prlimit")
MAX_DOWNLOAD = study_dataset.MAX_BYTES
MAX_OUTPUT = 16_000
APP = Path(__file__).resolve().parents[1]
MOEX_HOSTS = {"iss.moex.com", "www.moex.com"}
DOWNLOAD_ERRORS = {2: "invalid_url", 3: "non_public", 4: "certificate_error", 5: "http_error",
                   6: "download_limit", 7: "unsupported_type", 8: "network_error"}
PRIVATE_URL_VALUE = re.compile(
    r"[\w.%+-]+@[\w.-]+\.[a-z]{2,}|\b(?:bearer|basic)\s+[a-z\d+/=_-]+|"
    r"\b(?:gh[pousr]_|github_pat_|sk-(?:proj-)?|xox[baprs]-|AIza)[\w-]{16,}|"
    r"\beyJ[\w-]+\.[\w-]+\.[\w-]+", re.I)


def available(core) -> bool:
    return (core.prefs.get("study_console", False) is True
            and all(path.is_file() for path in (BWRAP, JQ, PRLIMIT)))


def command(value: str) -> list[str]:
    if not study_video.public_query(value, 500):
        return []
    try:
        args = shlex.split(value)
    except ValueError:
        return []
    if args == ["cat"] or args in (["wc", "-l"], ["wc", "-c"]):
        return args
    if len(args) == 3 and args[:2] == ["head", "-n"] and args[2].isascii() and args[2].isdecimal():
        return args if len(args[2]) <= 3 and int(args[2]) <= 100 else []
    if (len(args) >= 2 and args[0] == "jq" and not args[-1].startswith("-")
            and all(item in ("-r", "-c", "-R", "-s", "-e") for item in args[1:-1])):
        return args
    return []


def dataset_url(value: str) -> str:
    url = study_sources.allowed_url(value)
    if not url or study_sources.search_provider(url):
        return ""
    parts = urlsplit(url)
    if PRIVATE_URL_VALUE.search(unquote(parts.path)):
        return ""
    try:
        params = parse_qsl(parts.query, keep_blank_values=True, max_num_fields=40)
    except ValueError:
        return ""
    if any(browser_bridge.SECRET.search(key) or key.casefold() == "sig"
           or PRIVATE_URL_VALUE.search(key) or PRIVATE_URL_VALUE.search(item)
           or item and not study_video.public_query(item, 300) for key, item in params):
        return ""
    return url


@asynccontextmanager
async def child_process(argv):
    process = await asyncio.create_subprocess_exec(
        *argv, cwd=APP, env={"PATH": "/usr/bin", "LANG": "C.UTF-8"},
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        start_new_session=True,
    )

    try:
        yield process
    finally:
        if process.returncode is None:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
        process.stdin.close()
        async with asyncio.timeout(2):
            with suppress(BrokenPipeError, ConnectionResetError):
                await process.stdin.wait_closed()
            while await process.stdout.read(64_000):
                pass
            await process.wait()


async def _process(argv: list[str], *, limit: int, timeout: float, data: bytes = b"") -> tuple[int | None, bytes]:
    async with child_process(argv) as process:
        async def feed():
            try:
                process.stdin.write(data)
                await process.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                process.stdin.close()

        feeder = asyncio.create_task(feed())
        try:
            async with asyncio.timeout(timeout):
                try:
                    result = await process.stdout.readexactly(limit + 1)
                except asyncio.IncompleteReadError as end:
                    await feeder
                    return await process.wait(), end.partial
                return None, result[:limit]
        finally:
            feeder.cancel()
            with suppress(asyncio.CancelledError):
                await feeder


async def _input(url: str, cache: dict | None, *, max_cached: int = 2) -> tuple[bytes | None, dict]:
    if dataset_url(url) != url:
        return None, {"status": "invalid_url"}
    if cache is not None and url in cache:
        return cache[url], {"reused": True}
    code, content = await _process(
        [sys.executable, "-B", "-m", "heather.study_console", url],
        limit=MAX_DOWNLOAD, timeout=13,
    )
    if code != 0:
        return None, {"status": "download_limit" if code is None else DOWNLOAD_ERRORS.get(code, "network_error")}
    if cache is not None:
        while len(cache) >= max_cached:
            cache.pop(next(iter(cache)))
        cache[url] = content
    return content, {"reused": False}


async def inspect_dataset(url: str, *, cache: dict, keys=(), fields=(), years=()) -> dict:
    try:
        content, metadata = await _input(url, cache)
        if content is None:
            return metadata
        outcome = await asyncio.to_thread(study_dataset.inspect, content, keys=keys, fields=fields, years=years)
        return {**outcome, **metadata, "downloaded": len(content)}
    except TimeoutError:
        return {"status": "timeout"}
    except OSError:
        return {"status": "unavailable"}


def sandbox_argv(argv: list[str], *, readonly: tuple[Path, str] | None = None) -> list[str]:
    mount = ["--ro-bind", str(readonly[0]), readonly[1]] if readonly else []
    return [
        str(BWRAP), "--unshare-user", "--unshare-all", "--unshare-net", "--disable-userns", "--die-with-parent",
        "--new-session", "--cap-drop", "ALL", "--clearenv", "--ro-bind", "/usr", "/usr",
        "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib", "/lib64", "--dev", "/dev",
        "--dir", "/work", *mount, "--chdir", "/work", "--setenv", "LANG", "C.UTF-8", "--",
        str(PRLIMIT), "--as=268435456", "--cpu=5", "--nofile=32", "--fsize=0", "--core=0", "--", *argv,
    ]


async def collect(url: str, argv: list[str], *, cache: dict | None = None) -> dict:
    if not argv or argv != command(shlex.join(argv)):
        return {"status": "invalid_command"}
    try:
        content, metadata = await _input(url, cache)
        if content is None:
            return metadata
        executable = str(Path("/usr/bin") / argv[0])
        sandbox = sandbox_argv([executable, *argv[1:]])
        code, output = await _process(sandbox, limit=MAX_OUTPUT, timeout=6, data=content)
    except TimeoutError:
        return {"status": "timeout"}
    except OSError:
        return {"status": "unavailable"}
    if code not in (0, None):
        return {"status": "command_error", "exit_code": code}
    text = output.decode("utf-8", "replace")
    text = "".join(char for char in text if char.isprintable() or char in "\n\t")
    return {**metadata, "status": "ok" if text.strip() else "empty", "text": text, "downloaded": len(content),
            "truncated": code is None}


def _connection(host: str) -> http.client.HTTPSConnection:
    if host not in MOEX_HOSTS:
        return http.client.HTTPSConnection(host, timeout=6)
    # Reuse ISS's existing on-disk trust material and leaf check. The browser and OS trust stores are untouched.
    spec = importlib.util.spec_from_file_location("heather_moex_tls", config.MODULES / "deep-research" / "moex_tls.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.secure_connection(host, 6)


def _download(url: str) -> int:
    if dataset_url(url) != url:
        return 2
    target = urlsplit(url)
    if not target.hostname:
        return 2
    host = target.hostname.encode("idna").decode("ascii")
    conn = None
    try:
        addresses = [ipaddress.ip_address(row[4][0])
                     for row in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)]
        if not addresses or any(not ip.is_global or ip.is_multicast for ip in addresses):
            return 3
        address = str(min(addresses, key=lambda ip: ip.version))
        conn = _connection(host)
        # Connect to the checked DNS answer and still use the original host for SNI and TLS verification.
        conn._create_connection = lambda _, timeout, source: socket.create_connection((address, 443), timeout, source)
        path = target.path or "/"
        conn.request("GET", path + ("?" + target.query if target.query else ""),
                     headers={"Accept": "application/json, text/csv, text/plain, application/xml, text/html",
                              "User-Agent": "Heather public dataset reader"})
        response = conn.getresponse()
        if response.status != 200:
            return 5
        content_type = response.headers.get_content_type()
        if (not content_type.startswith("text/") and content_type not in
                ("application/json", "application/xml", "application/vnd.api+json")):
            return 7
        body = response.read(MAX_DOWNLOAD + 1)
        if len(body) > MAX_DOWNLOAD:
            return 6
        sys.stdout.buffer.write(body)
        return 0
    except ssl.SSLCertVerificationError:
        return 4
    except (ImportError, OSError, ValueError, http.client.HTTPException):
        return 8
    finally:
        if conn is not None:
            conn.close()


if __name__ == "__main__":
    sys.exit(_download(sys.argv[1]) if len(sys.argv) == 2 else 2)
