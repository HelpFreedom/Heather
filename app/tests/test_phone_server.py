"""Сервер связи с телефоном по-настоящему: TLS на свободных портах, клиент как телефон
(пиннинг отпечатка), сопряжение, вход по токену, отказы, звук туда и обратно, файлы."""

import asyncio
import hashlib
import json
import ssl
import struct
import tempfile
import unittest
from pathlib import Path

from heather import phone_link as P
from heather.phone import PhoneServer


def free_port() -> int:
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class Phone:
    """Клиент как в приложении: TLS, доверие только сертификату с отпечатком fp."""

    def __init__(self, port: int, fp: str | None):
        self.port, self.fp = port, fp

    async def connect(self):
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE           # проверяем отпечаток сами (как пиннинг)
        self.r, self.w = await asyncio.open_connection("127.0.0.1", self.port, ssl=ctx)
        der = self.w.get_extra_info("ssl_object").getpeercert(binary_form=True)
        self.seen_fp = hashlib.sha256(der).hexdigest()
        if self.fp is not None and self.seen_fp != self.fp:
            raise AssertionError("отпечаток не тот")
        return self

    async def send(self, obj):
        self.w.write(P.json_frame(obj))
        await self.w.drain()

    async def send_raw(self, data: bytes):
        self.w.write(data)
        await self.w.drain()

    async def recv(self, timeout=5):
        head = await asyncio.wait_for(self.r.readexactly(5), timeout)
        (n,) = struct.unpack(">I", head[:4])
        data = await asyncio.wait_for(self.r.readexactly(n - 1), timeout)
        kind = head[4:5]
        return (kind, json.loads(data)) if kind == P.KIND_JSON else (kind, data)

    async def recv_type(self, t, timeout=5):
        while True:
            kind, m = await self.recv(timeout)
            if kind == P.KIND_JSON and m.get("type") == t:
                return m

    async def closed(self, timeout=5) -> bool:
        try:
            while True:
                if not await asyncio.wait_for(self.r.read(65536), timeout):
                    return True
        except (ConnectionError, ssl.SSLError, OSError):
            return True
        except asyncio.TimeoutError:
            return False

    def close(self):
        self.w.close()


class ServerTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name) / "phone"
        self.cmds, self.audio, self.hellos, self.gone = [], [], [], []

        async def on_cmd(c, cmd):
            self.cmds.append((c.dev_id, cmd))
            if cmd.get("cmd") == "echo":
                c.send({"type": "echo", "v": cmd.get("v")})

        self.lan, self.tun = free_port(), free_port()
        self.srv = PhoneServer(on_cmd, lambda c, pcm: self.audio.append(pcm),
                               lambda c: self.hellos.append(c), lambda c: self.gone.append(c),
                               conf_dir=self.dir, tunnel_bin=Path("/nonexistent"),
                               lan_port=self.lan, tunnel_port=self.tun, beacon_port=0,
                               lan_host="127.0.0.1")
        await self.srv.start()

    async def asyncTearDown(self):
        await self.srv.stop()
        self.tmp.cleanup()

    async def pair(self) -> str:
        code = self.srv.new_pair_code()["code"]
        ph = await Phone(self.lan, None).connect()
        self.assertEqual(ph.seen_fp, self.srv.fp)
        await ph.send({"op": "pair", "code": code, "name": "Redmi", "node_id": "c" * 64})
        _k, m = await ph.recv()
        self.assertEqual(m["type"], "paired")
        self.assertEqual(m["fp"], self.srv.fp)
        self.assertTrue(await ph.closed())
        self.assertEqual((self.dir / "allow.txt").read_text(), "c" * 64 + "\n")
        return m["token"]

    async def login(self, token, port=None, fresh=False) -> Phone:
        ph = await Phone(port or self.lan, self.srv.fp).connect()
        await ph.send({"op": "hello", "token": token, "fresh": fresh})
        m = await ph.recv_type("welcome")
        self.assertFalse(m["internet"])
        return ph

    async def test_pair_then_login_both_ports(self):
        token = await self.pair()
        ph = await self.login(token, fresh=True)
        self.assertTrue(self.hellos[-1].fresh)
        await ph.send({"cmd": "echo", "v": 7})
        self.assertEqual((await ph.recv_type("echo"))["v"], 7)
        await ph.send({"cmd": "ping"})
        await ph.recv_type("pong")
        ph.close()
        ph2 = await self.login(token, port=self.tun)          # из туннеля — тот же вход
        self.assertEqual(self.hellos[-1].via, "tunnel")
        ph2.close()

    async def test_unknown_token_refused(self):
        await self.pair()
        ph = await Phone(self.lan, self.srv.fp).connect()
        await ph.send({"op": "hello", "token": "0" * 64})
        _k, m = await ph.recv()
        self.assertEqual(m, {"type": "error", "code": "unauthorized"})
        self.assertTrue(await ph.closed())
        self.assertEqual(self.hellos, [])

    async def test_command_before_login_refused(self):
        ph = await Phone(self.lan, self.srv.fp).connect()
        await ph.send({"cmd": "send", "text": "привет"})
        self.assertTrue(await ph.closed())
        self.assertEqual(self.cmds, [])

    async def test_pairing_not_via_tunnel(self):
        code = self.srv.new_pair_code()["code"]
        ph = await Phone(self.tun, self.srv.fp).connect()
        await ph.send({"op": "pair", "code": code, "name": "x"})
        _k, m = await ph.recv()
        self.assertEqual(m["code"], "pair_tunnel")
        self.assertEqual(self.srv.devices.devices, [])
        self.assertTrue(self.srv.guard.active())               # код не потрачен

    async def test_wrong_and_expired_code(self):
        self.srv.new_pair_code()
        ph = await Phone(self.lan, None).connect()
        await ph.send({"op": "pair", "code": "0000000000", "name": "x"})
        self.assertEqual((await ph.recv())[1]["code"], "pair_wrong")
        self.srv.guard.expires = 0                             # код истёк
        ph = await Phone(self.lan, None).connect()
        await ph.send({"op": "pair", "code": self.srv.guard.code, "name": "x"})
        self.assertEqual((await ph.recv())[1]["code"], "pair_expired")
        self.assertEqual(self.srv.devices.devices, [])

    async def test_audio_in_and_voice_out(self):
        token = await self.pair()
        ph = await self.login(token)
        await ph.send_raw(P.frame(P.KIND_AUDIO, b"\0\1" * 640))
        for _ in range(50):
            if self.audio:
                break
            await asyncio.sleep(0.02)
        self.assertEqual(self.audio, [b"\0\1" * 640])
        dev = self.hellos[-1].dev_id
        player = self.srv.player(dev)
        await player.start()
        m = await ph.recv_type("audio_begin")
        await player.write(b"ID3" + b"x" * 70000)               # больше куска — делится
        got = b""
        while len(got) < 70003:
            kind, data = await ph.recv()
            self.assertEqual(kind, P.KIND_MP3)
            self.assertEqual(struct.unpack(">I", data[:4])[0], m["sid"])
            got += data[4:]
        self.assertEqual(got, b"ID3" + b"x" * 70000)
        closing = asyncio.create_task(player.close())
        await ph.recv_type("audio_end")
        await asyncio.sleep(0.1)
        self.assertFalse(closing.done())                        # ждёт, пока телефон доиграет
        await ph.send({"cmd": "played", "sid": m["sid"]})
        await asyncio.wait_for(closing, 3)

    async def test_disconnect_releases_player(self):
        token = await self.pair()
        ph = await self.login(token)
        player = self.srv.player(self.hellos[-1].dev_id)
        await player.start()
        closing = asyncio.create_task(player.close())
        await ph.recv_type("audio_end")
        ph.close()
        await asyncio.wait_for(closing, 3)                      # не висит до тайм-аута
        for _ in range(50):
            if self.gone:
                break
            await asyncio.sleep(0.02)
        self.assertEqual(len(self.gone), 1)
        with self.assertRaises(ConnectionError):
            await self.srv.player(self.hellos[-1].dev_id).start()

    async def test_oversized_frame_drops_connection(self):
        token = await self.pair()
        ph = await self.login(token)
        await ph.send_raw(struct.pack(">I", P.MAX_AUDIO + 100) + P.KIND_AUDIO)
        self.assertTrue(await ph.closed())

    async def test_home_only_tells_tunnel_phone_before_closing(self):
        """22.11: компьютер переключили на «только дома», телефон в туннеле просто потерял связь
        и час стучался в закрытый туннель. Теперь он сначала получает «net: home»."""
        token = await self.pair()
        self.srv.devices.set_internet(True)
        lan = await Phone(self.lan, self.srv.fp).connect()
        await lan.send({"op": "hello", "token": token})
        self.assertTrue((await lan.recv_type("welcome"))["internet"])
        tun = await Phone(self.tun, self.srv.fp).connect()
        await tun.send({"op": "hello", "token": token})
        await tun.recv_type("welcome")
        self.srv.set_internet(False)
        self.assertEqual((await tun.recv_type("net"))["net"], "home")
        self.assertTrue(await tun.closed())
        await lan.send({"cmd": "ping"})                    # домашнее соединение живо
        await lan.recv_type("pong")
        lan.close()

    async def test_beacon_says_which_net_is_chosen(self):
        from heather.phone import _Beacon
        sent = []

        class T:
            def sendto(self, data, addr):
                sent.append((json.loads(data), addr))

        b = _Beacon(self.srv)
        b.connection_made(T())
        b.datagram_received(b"HEATHER?\n", ("10.42.0.23", 5000))
        self.assertEqual(sent[-1][0]["net"], "home")
        self.assertEqual(sent[-1][0]["fp"], self.srv.fp)
        self.srv.devices.set_internet(True)
        b.datagram_received(b"HEATHER?", ("10.42.0.23", 5000))
        self.assertEqual(sent[-1][0]["net"], "everywhere")
        b.datagram_received(b"HEATHER?", ("8.8.8.8", 5000))        # чужим — молчание
        self.assertEqual(len(sent), 2)

    async def test_revoke_cuts_live_connection(self):
        token = await self.pair()
        ph = await self.login(token)
        dev = self.srv.revoke(self.hellos[-1].dev_id)
        self.assertIsNotNone(dev)
        await ph.recv_type("revoked")
        self.assertTrue(await ph.closed())
        self.assertEqual((self.dir / "allow.txt").read_text(), "")
        ph2 = await Phone(self.lan, self.srv.fp).connect()
        await ph2.send({"op": "hello", "token": token})
        self.assertEqual((await ph2.recv())[1]["code"], "unauthorized")

    async def test_file_streaming(self):
        token = await self.pair()
        ph = await self.login(token)
        f = Path(self.tmp.name) / "pic.jpg"
        f.write_bytes(bytes(range(256)) * 2000)
        await self.srv.send_file(self.hellos[-1], 9, f, {"name": "pic.jpg", "size": 512000})
        got = b""
        while True:
            kind, data = await ph.recv()
            if kind == P.KIND_FILE:
                self.assertEqual(struct.unpack(">I", data[:4])[0], 9)
                got += data[4:]
            elif data.get("type") == "file_end":
                break
        self.assertEqual(got, f.read_bytes())


if __name__ == "__main__":
    unittest.main()
