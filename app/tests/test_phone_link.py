"""Связь с телефоном без сети: кадры, устройства (только хэши токенов), сопряжение и защита
от подбора кода, сертификат."""

import asyncio
import json
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

from heather import phone_link as P


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class FrameTest(unittest.IsolatedAsyncioTestCase):
    async def read(self, data: bytes, authed: bool):
        r = asyncio.StreamReader()
        r.feed_data(data)
        r.feed_eof()
        return await P.read_frame(r, authed)

    async def test_roundtrip(self):
        k, d = await self.read(P.json_frame({"op": "hello", "x": "ё"}), authed=False)
        self.assertEqual(k, P.KIND_JSON)
        self.assertEqual(json.loads(d), {"op": "hello", "x": "ё"})
        k, d = await self.read(P.frame(P.KIND_AUDIO, b"\1\2" * 100), authed=True)
        self.assertEqual((k, d), (P.KIND_AUDIO, b"\1\2" * 100))

    async def test_before_login_only_small_json(self):
        with self.assertRaises(P.ProtocolError):
            await self.read(P.frame(P.KIND_AUDIO, b"x"), authed=False)
        with self.assertRaises(P.ProtocolError):
            await self.read(P.json_frame({"pad": "x" * 5000}), authed=False)

    async def test_size_checked_before_body(self):
        # заявлено 100 МБ, тела нет: отказ сразу, без попытки читать/копить
        head = (100 * 1024 * 1024).to_bytes(4, "big") + P.KIND_JSON
        with self.assertRaises(P.ProtocolError):
            await self.read(head, authed=True)

    async def test_phone_cannot_send_server_kinds(self):
        for kind in (P.KIND_MP3, P.KIND_FILE, b"Z"):
            with self.assertRaises(P.ProtocolError):
                await self.read(P.frame(kind, b"x"), authed=True)


class DevicesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "phone" / "secrets.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_token_never_stored(self):
        d = P.Devices(self.path)
        token, dev = d.add("Redmi\x1b[2J", "a" * 64)
        raw = self.path.read_text()
        self.assertNotIn(token, raw)
        self.assertIn(P.token_hash(token), raw)
        self.assertEqual(dev["name"], "Redmi[2J")            # управляющие символы вырезаны
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.path.parent.stat().st_mode), 0o700)

    def test_verify_and_revoke(self):
        d = P.Devices(self.path)
        token, dev = d.add("телефон")
        self.assertIs(d.verify(token), dev)
        self.assertIsNone(d.verify(token + "0"))
        self.assertIsNone(d.verify(""))
        self.assertIsNone(d.verify(None))
        self.assertIsNone(d.verify("x" * 5000))
        d2 = P.Devices(self.path)                              # пережил перезапуск
        self.assertEqual(d2.verify(token)["id"], dev["id"])
        self.assertIsNotNone(d2.revoke(dev["id"]))
        self.assertIsNone(P.Devices(self.path).verify(token))

    def test_nodes(self):
        d = P.Devices(self.path)
        _t, dev = d.add("a", "not-a-node")
        self.assertEqual(d.allowed_nodes(), [])
        self.assertTrue(d.set_node(dev["id"], "b" * 64))
        self.assertFalse(d.set_node(dev["id"], "B" * 64))      # только нижний регистр hex
        self.assertEqual(d.allowed_nodes(), ["b" * 64])
        allow = Path(self.tmp.name) / "allow.txt"
        P.write_allow_file(allow, d.allowed_nodes() + ["evil"])
        self.assertEqual(allow.read_text(), "b" * 64 + "\n")
        self.assertEqual(stat.S_IMODE(allow.stat().st_mode), 0o600)

    def test_broken_file_is_empty_not_open(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text("{битый")
        d = P.Devices(self.path)
        self.assertEqual(d.devices, [])
        self.assertFalse(d.internet)


class PairGuardTest(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.g = P.PairGuard(self.clock)

    def test_no_code_no_pairing(self):
        self.assertEqual(self.g.check("192.168.1.5", ""), (False, "expired"))

    def test_one_time(self):
        code = self.g.new_code()
        self.assertEqual(len(code), 10)
        self.assertEqual(self.g.check("192.168.1.5", code.lower()), (True, ""))
        self.assertEqual(self.g.check("192.168.1.6", code), (False, "expired"))

    def test_ttl(self):
        code = self.g.new_code()
        self.clock.t += P.PAIR_TTL_S + 1
        self.assertEqual(self.g.check("192.168.1.5", code), (False, "expired"))

    def test_escalating_block_per_address(self):
        code = self.g.new_code()
        for _ in range(5):
            self.assertEqual(self.g.check("10.0.0.9", "WRONG")[1], "wrong")
        self.assertEqual(self.g.check("10.0.0.9", code), (False, "blocked"))   # даже верный
        self.assertAlmostEqual(self.g.blocked_for("10.0.0.9"), P.PAIR_BLOCK_S)
        self.assertEqual(self.g.check("10.0.0.10", code), (True, ""))         # другой адрес — можно
        self.clock.t += P.PAIR_BLOCK_S + 1
        self.g.new_code()
        for _ in range(5):
            self.g.check("10.0.0.9", "WRONG")
        self.assertAlmostEqual(self.g.blocked_for("10.0.0.9"), 2 * P.PAIR_BLOCK_S)  # вдвое дольше
        for _ in range(12):                                     # потолок — сутки
            self.clock.t += P.PAIR_BLOCK_MAX_S + 1
            self.g.new_code()
            for _ in range(5):
                self.g.check("10.0.0.9", "WRONG")
        self.assertLessEqual(self.g.blocked_for("10.0.0.9"), P.PAIR_BLOCK_MAX_S)

    def test_global_cap_across_addresses(self):
        code = self.g.new_code()
        for i in range(P.PAIR_FAIL_TOTAL_MAX):
            self.g.check(f"10.0.{i}.1", "WRONG")
        self.assertEqual(self.g.check("10.9.9.9", code), (False, "exhausted"))
        self.assertTrue(self.g.check("10.9.9.9", self.g.new_code())[0])      # новый код — новый счёт


class MiscTest(unittest.TestCase):
    def test_private(self):
        for ip in ("10.1.2.3", "192.168.0.10", "172.16.5.5", "172.31.0.1", "127.0.0.1",
                   "169.254.1.1", "::1", "fe80::1", "fd00::5", "::ffff:192.168.1.2"):
            self.assertTrue(P.is_private(ip), ip)
        for ip in ("8.8.8.8", "172.32.0.1", "100.64.0.1", "2001:db8::1", "::ffff:1.1.1.1"):
            self.assertFalse(P.is_private(ip), ip)

    def test_cert_and_fingerprint(self):
        with tempfile.TemporaryDirectory() as t:
            d = Path(t) / "phone"
            fp = P.ensure_cert(d)
            self.assertEqual(stat.S_IMODE((d / "key.pem").stat().st_mode), 0o600)
            out = subprocess.run(["openssl", "x509", "-in", str(d / "cert.pem"), "-noout",
                                  "-fingerprint", "-sha256"], capture_output=True, text=True).stdout
            self.assertEqual(out.split("=", 1)[1].strip().replace(":", "").lower(), fp)
            self.assertEqual(P.ensure_cert(d), fp)               # второй раз — тот же


if __name__ == "__main__":
    unittest.main()
