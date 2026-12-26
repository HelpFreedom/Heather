"""TLS-клиент с проверкой имени, цепочки и отпечатка для двух доменов Мосбиржи."""

from functools import lru_cache
from hashlib import sha256
from http.client import HTTPSConnection
from pathlib import Path
import ssl
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler


ROOT_FILE = Path(__file__).with_name("moex-root.pem")
ROOT_SHA256 = "d26d2d0231b7c39f92cc738512ba54103519e4405d68b5bd703e9788ca8ecf31"
MOEX_HOSTS = frozenset({"www.moex.com", "iss.moex.com"})
# Оба имени проверены отдельными TLS-подключениями 04.12.2026. При смене сертификата нужна новая сверка.
LEAF_SHA256 = "a9594e7392c87fb0c882cb711ddaa0633d1756253e567eaab079f83012a6391b"


def is_moex_origin(url: str) -> bool:
    try:
        target = urlsplit(url)
        return (target.scheme == "https" and target.hostname in MOEX_HOSTS
                and target.port in (None, 443) and target.username is None
                and target.password is None and "\\" not in target.netloc)
    except ValueError:
        return False


@lru_cache(maxsize=1)
def _context() -> ssl.SSLContext:
    try:
        root = ssl.PEM_cert_to_DER_cert(ROOT_FILE.read_text("ascii").strip())
    except (OSError, ValueError) as e:
        raise ssl.SSLCertVerificationError("не удалось прочитать корневой сертификат Мосбиржи") from e
    if sha256(root).hexdigest() != ROOT_SHA256:
        raise ssl.SSLCertVerificationError("отпечаток корневого сертификата Мосбиржи не совпал")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.verify_flags |= ssl.VERIFY_X509_STRICT
    context.load_verify_locations(cadata=ssl.DER_cert_to_PEM_cert(root))
    return context


class _MoexConnection(HTTPSConnection):
    def connect(self):
        super().connect()
        peer = self.sock.getpeercert(binary_form=True)
        if peer is None or sha256(peer).hexdigest() != LEAF_SHA256:
            self.close()
            raise ssl.SSLCertVerificationError("отпечаток серверного сертификата Мосбиржи не совпал")


def secure_connection(host: str, timeout: float) -> HTTPSConnection:
    if host not in MOEX_HOSTS:
        raise ValueError("адрес вне проверенных HTTPS-доменов Мосбиржи")
    return _MoexConnection(host, timeout=timeout, context=_context())


class MoexHTTPSHandler(HTTPSHandler):
    def https_open(self, req):
        if not is_moex_origin(req.full_url):
            raise ssl.SSLCertVerificationError("адрес вне проверенных HTTPS-доменов Мосбиржи")
        return self.do_open(_MoexConnection, req, context=_context())


class MoexRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not is_moex_origin(newurl) or urlsplit(newurl).hostname != urlsplit(req.full_url).hostname:
            fp.close()
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)
