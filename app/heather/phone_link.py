"""Связь с телефоном: всё, что можно проверить без сети, — кадры протокола, доверенные
устройства, код сопряжения и защита от его подбора, сертификат.

Устроено по образцу моста claude-bridge (github.com/HelpFreedom/claude-bridge), но целиком
внутри Хизер:
  * TLS с самоподписанным сертификатом; телефон доверяет только его отпечатку (пиннинг);
  * сопряжение — одноразовый код на 10 минут (QR или вручную), только по домашней сети;
  * постоянный токен устройства хранится здесь только как SHA-256: файл, даже прочитанный,
    не даёт войти; сверка — за постоянное время;
  * подбор кода: 5 неверных попыток с адреса — блок 15 мин, каждый следующий блок вдвое
    дольше (до суток); плюс общий предел 50 неверных попыток на один код;
  * всё, что не подтверждено, — отказ.

Кадр: 4 байта длины (big-endian, без самих этих байтов) + 1 байт вида + данные.
  J — JSON (UTF-8);  A — звук телефона (PCM s16le 16 кГц моно);
  M — её голос (4 байта номера реплики + кусок MP3);  F — файл (4 байта номера запроса +
  кусок). Пределы размеров — по виду кадра; до входа — только маленький J.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import socket
import struct
import subprocess
import time
from pathlib import Path

KIND_JSON = b"J"
KIND_AUDIO = b"A"
KIND_MP3 = b"M"
KIND_FILE = b"F"

MAX_HELLO = 4096                      # до входа: hello/pair
MAX_JSON = 40 * 1024 * 1024           # файл с телефона (base64) — до ~28 МБ
MAX_AUDIO = 64 * 1024
UPLOAD_MAX_BYTES = 25 * 1024 * 1024   # сам файл с телефона

PAIR_TTL_S = 10 * 60
PAIR_FAILS_PER_ADDR = 5
PAIR_BLOCK_S = 15 * 60
PAIR_BLOCK_MAX_S = 24 * 3600
PAIR_FAIL_TOTAL_MAX = 50

LAN_PORT = 8795                       # TLS для домашней сети (и сопряжение)
TUNNEL_PORT = 8796                    # TLS только на 127.0.0.1 — вход из туннеля iroh
BEACON_PORT = 8797                    # UDP: «HEATHER?» → адрес и отпечаток (только частным сетям)


class ProtocolError(Exception):
    pass


# ------------------------------------------------------------------------------ кадры
def frame(kind: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", len(payload) + 1) + kind + payload


def json_frame(obj: dict) -> bytes:
    return frame(KIND_JSON, json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode())


def limit_for(kind: bytes, authed: bool) -> int:
    if not authed:
        return MAX_HELLO if kind == KIND_JSON else -1
    return {KIND_JSON: MAX_JSON, KIND_AUDIO: MAX_AUDIO}.get(kind, -1)


async def read_frame(reader, authed: bool) -> tuple[bytes, bytes]:
    """(вид, данные). ProtocolError — чужой вид или слишком большой кадр (до чтения тела)."""
    head = await reader.readexactly(5)
    (n,) = struct.unpack(">I", head[:4])
    kind = head[4:5]
    lim = limit_for(kind, authed)
    if lim < 0:
        raise ProtocolError(f"вид кадра {kind!r} не принимается")
    if n < 1 or n - 1 > lim:
        raise ProtocolError(f"кадр {kind!r} размером {n - 1} больше предела {lim}")
    return kind, await reader.readexactly(n - 1)


# ------------------------------------------------------------------------------ сравнение
def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def safe_eq(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())


def is_private(ip: str) -> bool:
    """RFC1918, link-local, loopback (в т.ч. IPv4 внутри IPv6)."""
    if ip.startswith("::ffff:"):
        ip = ip[7:]
    parts = ip.split(".")
    if len(parts) == 4 and all(p.isdigit() and 0 <= int(p) <= 255 for p in parts):
        a, b = int(parts[0]), int(parts[1])
        return (a == 10 or a == 127 or (a == 172 and 16 <= b <= 31) or (a == 192 and b == 168)
                or (a == 169 and b == 254))
    low = ip.lower()
    return low == "::1" or low.startswith("fe80:") or low.startswith(("fc", "fd"))


# ------------------------------------------------------------------------------ устройства
class Devices:
    """config/phone/secrets.json (0600): устройства (хэш токена, NodeId iroh) и выбор
    «только дома / везде». Сам токен здесь не хранится."""

    def __init__(self, path: Path):
        self.path = path
        self.data = {"devices": [], "internet": False}
        try:
            d = json.loads(path.read_text("utf-8"))
            if isinstance(d, dict) and isinstance(d.get("devices"), list):
                self.data["devices"] = [x for x in d["devices"] if isinstance(x, dict)
                                        and isinstance(x.get("token_sha256"), str)]
                self.data["internet"] = bool(d.get("internet", False))
        except (OSError, ValueError):
            pass

    @property
    def devices(self) -> list[dict]:
        return self.data["devices"]

    @property
    def internet(self) -> bool:
        return bool(self.data["internet"])

    def set_internet(self, on: bool) -> None:
        self.data["internet"] = bool(on)
        self.save()

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(self.path.parent, 0o700)
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(self.data, f, ensure_ascii=False, indent=1)
        os.chmod(tmp, 0o600)
        tmp.replace(self.path)

    def verify(self, token: str) -> dict | None:
        """Устройство по токену. Сверяются все записи (время не зависит от того, какая
        совпала)."""
        if not isinstance(token, str) or not token or len(token) > 200:
            return None
        h = token_hash(token)
        found = None
        for d in self.devices:
            if safe_eq(d["token_sha256"], h):
                found = d
        return found

    def add(self, name: str, node_id: str = "") -> tuple[str, dict]:
        token = secrets.token_hex(32)
        h = token_hash(token)
        dev = {"id": h[:12], "name": clean_name(name), "token_sha256": h,
               "node_id": node_id if valid_node(node_id) else "",
               "added": time.strftime("%Y-%m-%d %H:%M")}
        self.devices.append(dev)
        self.save()
        return token, dev

    def revoke(self, dev_id: str) -> dict | None:
        for i, d in enumerate(self.devices):
            if d["id"] == dev_id:
                del self.devices[i]
                self.save()
                return d
        return None

    def set_node(self, dev_id: str, node_id: str) -> bool:
        if not valid_node(node_id):
            return False
        for d in self.devices:
            if d["id"] == dev_id and d.get("node_id") != node_id:
                d["node_id"] = node_id
                self.save()
                return True
        return False

    def allowed_nodes(self) -> list[str]:
        return [d["node_id"] for d in self.devices if valid_node(d.get("node_id", ""))]


def valid_node(n) -> bool:
    return isinstance(n, str) and len(n) == 64 and all(c in "0123456789abcdef" for c in n)


def clean_name(name) -> str:
    s = "".join(ch for ch in str(name or "") if ch.isprintable())[:64].strip()
    return s or "телефон"


# ------------------------------------------------------------------------------ сопряжение
class PairGuard:
    """Одноразовый код на 10 минут и защита от его подбора."""

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.code = ""
        self.expires = 0.0
        self.fail_total = 0
        self.addr: dict[str, dict] = {}      # адрес → {fails, blocks, until}

    def new_code(self) -> str:
        self.code = secrets.token_hex(5).upper()       # 40 бит
        self.expires = self.clock() + PAIR_TTL_S
        self.fail_total = 0
        return self.code

    def active(self) -> bool:
        return bool(self.code) and self.clock() < self.expires

    def blocked_for(self, addr: str) -> float:
        a = self.addr.get(addr)
        return max(0.0, a["until"] - self.clock()) if a else 0.0

    def check(self, addr: str, code) -> tuple[bool, str]:
        """(успех, причина отказа). Успех гасит код (одноразовый)."""
        now = self.clock()
        if len(self.addr) > 4096:            # рост карты: только адреса без блокировки
            self.addr = {k: v for k, v in self.addr.items() if v["until"] > now}
        a = self.addr.setdefault(addr, {"fails": 0, "blocks": 0, "until": 0.0})
        if a["until"] > now:
            return False, "blocked"
        if self.fail_total >= PAIR_FAIL_TOTAL_MAX:
            return False, "exhausted"
        if not self.active():
            return False, "expired"
        if not isinstance(code, str) or not safe_eq(code.strip().upper(), self.code):
            a["fails"] += 1
            self.fail_total += 1
            if a["fails"] >= PAIR_FAILS_PER_ADDR:
                a["fails"] = 0
                a["blocks"] += 1
                a["until"] = now + min(PAIR_BLOCK_S * 2 ** (a["blocks"] - 1), PAIR_BLOCK_MAX_S)
            return False, "wrong"
        a["fails"] = 0
        self.code = ""
        self.expires = 0.0
        return True, ""


PAIR_ERRORS = {
    "blocked": "слишком много неверных попыток — сопряжение с этого адреса временно закрыто",
    "exhausted": "слишком много неверных попыток — попроси новый код (heather-ctl pair)",
    "expired": "кода нет или он истёк — попроси новый (heather-ctl pair)",
    "wrong": "неверный код",
    "tunnel": "сопряжение — только в домашней сети",
}


# ------------------------------------------------------------------------------ сертификат
def ensure_cert(d: Path) -> str:
    """Самоподписанный сертификат (10 лет) в d; возвращает отпечаток SHA-256 (hex) DER."""
    d.mkdir(parents=True, exist_ok=True)
    os.chmod(d, 0o700)
    cert, key = d / "cert.pem", d / "key.pem"
    if not cert.exists() or not key.exists():
        old = os.umask(0o077)
        try:
            subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt",
                            "ec_paramgen_curve:prime256v1", "-keyout", str(key), "-out", str(cert),
                            "-days", "3650", "-nodes", "-subj", "/CN=heather"],
                           check=True, capture_output=True, timeout=30)
        finally:
            os.umask(old)
    os.chmod(key, 0o600)
    return fingerprint(cert)


def fingerprint(cert_pem: Path) -> str:
    import base64
    import re
    txt = cert_pem.read_text("ascii")
    b64 = re.search(r"-----BEGIN CERTIFICATE-----(.+?)-----END CERTIFICATE-----", txt, re.S)
    if not b64:
        raise ValueError("нет сертификата")
    der = base64.b64decode("".join(b64.group(1).split()))
    return hashlib.sha256(der).hexdigest()


def lan_address() -> str:
    """Адрес компьютера в домашней сети (для QR): через какой интерфейс идёт наружу."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.168.255.255", 9))      # пакет не уходит: только выбор маршрута
        ip = s.getsockname()[0]
    except OSError:
        ip = "127.0.0.1"
    finally:
        s.close()
    return ip


def write_allow_file(path: Path, nodes: list[str]) -> None:
    fd = os.open(path.with_suffix(".tmp"), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write("".join(n + "\n" for n in nodes if valid_node(n)))
    path.with_suffix(".tmp").replace(path)
