"""Связь с телефоном: сервер в демоне Хизер.

Слушает:
  * TLS :8795 на всех адресах — домашняя сеть (и единственное место для сопряжения);
  * TLS :8796 на 127.0.0.1 — сюда пробрасывает туннель iroh (heather-tunnel listen), когда
    выбрано «везде»: телефон вне дома приходит через p2p-соединение (прямое или через релей),
    туннель пускает только узлы сопряжённых телефонов, дальше — тот же вход по токену;
  * UDP :8797 — «HEATHER?» из частной сети → порт и отпечаток (телефон находит компьютер дома).

Каждый клиент сначала предъявляет токен (hello) или код сопряжения (pair, только :8795).
Дальше — те же сообщения, что окно на компьютере получает от ядра, и команды из короткого
списка (решает ядро). Звук только в памяти; в журнал — ни слов, ни звука.
"""

from __future__ import annotations

import asyncio
import ctypes
import itertools
import json
import logging
import os
import signal
import socket
import ssl
import struct
import time
from pathlib import Path
from typing import Awaitable, Callable

from . import config
from . import phone_link as P
from .speech import Player

log = logging.getLogger("heather.phone")

HELLO_TIMEOUT = 10
IDLE_TIMEOUT = 75                 # телефон пингует раз в 20 с
QUEUE_MAX = 512                   # кадров в очереди к одному телефону
FILE_CHUNK = 192 * 1024
PLAYED_TIMEOUT = 120
NET_NOTICE_S = 1.5                # «только дома»: столько туннель ещё живёт, чтобы телефон узнал


def _pdeathsig() -> None:
    try:
        ctypes.CDLL("libc.so.6", use_errno=True).prctl(1, signal.SIGTERM)   # PR_SET_PDEATHSIG
    except OSError:
        pass


class Client:
    """Одно соединение с телефоном."""

    _ids = itertools.count(1)

    def __init__(self, server: "PhoneServer", reader, writer, via: str):
        self.server = server
        self.reader = reader
        self.writer = writer
        self.via = via                       # lan | tunnel
        self.cid = next(Client._ids)
        self.device: dict | None = None
        self.fresh = False                   # приложение только что запущено
        self.q: asyncio.Queue = asyncio.Queue(QUEUE_MAX)
        self.alive = True
        self._closed = False
        self.disconnected = asyncio.Event()
        self.last_rx = time.monotonic()
        self.sender: asyncio.Task | None = None
        peer = writer.get_extra_info("peername")
        self.addr = peer[0] if peer else "?"

    @property
    def dev_id(self) -> str:
        return self.device["id"] if self.device else ""

    def send(self, obj: dict) -> None:
        """Без ожидания (из синхронного кода ядра). Телефон не успевает — соединение рвётся:
        лучше переподключиться и получить свежую историю, чем копить память."""
        self.send_raw(P.json_frame(obj))

    def send_raw(self, data: bytes) -> None:
        if not self.alive:
            return
        try:
            self.q.put_nowait(data)
        except asyncio.QueueFull:
            log.warning("телефон %s не успевает принимать — рву соединение", self.dev_id or self.cid)
            self.close()

    async def put(self, data: bytes) -> None:
        """С ожиданием места в очереди (звук, файлы)."""
        if not self.alive:
            raise ConnectionError("телефон отключился")
        try:
            self.q.put_nowait(data)
        except asyncio.QueueFull:
            pending = asyncio.create_task(self.q.put(data))
            gone = asyncio.create_task(self.disconnected.wait())
            try:
                await asyncio.wait((pending, gone), return_when=asyncio.FIRST_COMPLETED)
            finally:
                pending.cancel()
                gone.cancel()
                await asyncio.gather(pending, gone, return_exceptions=True)
        if not self.alive:
            raise ConnectionError("телефон отключился")

    async def _send_loop(self) -> None:
        try:
            while True:
                data = await self.q.get()
                if data is None:
                    break
                self.writer.write(data)
                await self.writer.drain()
        except (ConnectionError, OSError, ssl.SSLError):
            pass
        finally:
            self.close()

    def close(self, flush: bool = False) -> None:
        """flush — сначала дослать то, что уже в очереди (например, «отозван»)."""
        if self._closed:
            return
        self.disconnected.set()
        if flush and self.sender is not None and not self.sender.done():
            self.alive = False                   # нового не принимаем
            try:
                self.q.put_nowait(None)          # отправитель дошлёт очередь и закроет
                return
            except asyncio.QueueFull:
                pass
        self._closed = True
        self.alive = False
        try:
            self.q.put_nowait(None)
        except asyncio.QueueFull:
            pass
        try:
            self.writer.close()
        except Exception:  # noqa: BLE001
            pass
        self.server._gone(self)


class PhonePlayer(Player):
    """Её голос — в наушники телефона: куски MP3 от ElevenLabs как есть. close() ждёт, пока
    телефон доиграет (тогда ядро и включит микрофон обратно — с запасом echo_tail)."""

    _sids = itertools.count(1)

    def __init__(self, server: "PhoneServer", dev_id: str):
        self.server = server
        self.dev_id = dev_id
        self.sid = next(PhonePlayer._sids)
        self.client: Client | None = None
        self.played: asyncio.Future | None = None
        self.sent = 0

    async def start(self) -> None:
        c = self.server.device_client(self.dev_id)
        if c is None:
            raise ConnectionError("телефон не на связи")
        self.client = c
        self.played = self.server._expect_played(c, self.sid)
        c.send({"type": "audio_begin", "sid": self.sid})

    async def write(self, pcm: bytes) -> None:
        mp3 = pcm                            # для телефона это MP3 от ElevenLabs, не PCM
        c = self.client
        if c is None or not c.alive:
            raise ConnectionError("телефон отключился")
        for i in range(0, len(mp3), 32 * 1024):
            await c.put(P.frame(P.KIND_MP3, struct.pack(">I", self.sid) + mp3[i:i + 32 * 1024]))
        self.sent += len(mp3)

    async def close(self) -> None:
        c = self.client
        if c is None:
            return
        c.send({"type": "audio_end", "sid": self.sid})
        if self.played is not None and c.alive:
            try:
                await asyncio.wait_for(asyncio.shield(self.played), PLAYED_TIMEOUT)
            except asyncio.TimeoutError:
                log.warning("телефон не сказал, что доиграл реплику — считаю, что доиграл")
        self.server._forget_played(self.sid)

    def kill(self) -> None:
        c = self.client
        if c is not None:
            c.send({"type": "audio_stop", "sid": self.sid})
        self.server._forget_played(self.sid)


class PhoneServer:
    def __init__(self, on_command: Callable[[Client, dict], Awaitable[None]],
                 on_audio: Callable[[Client, bytes], None],
                 on_hello: Callable[[Client], None],
                 on_gone: Callable[[Client], None],
                 conf_dir: Path | None = None, tunnel_bin: Path | None = None,
                 lan_port: int = P.LAN_PORT, tunnel_port: int = P.TUNNEL_PORT,
                 beacon_port: int = P.BEACON_PORT, lan_host: str = "0.0.0.0"):
        self.on_command = on_command
        self.on_audio = on_audio
        self.on_hello = on_hello
        self.on_gone = on_gone
        self.dir = conf_dir if conf_dir is not None else config.PHONE_DIR
        self.tunnel_bin = tunnel_bin if tunnel_bin is not None else config.TUNNEL_BIN
        self.lan_port, self.tunnel_port, self.beacon_port = lan_port, tunnel_port, beacon_port
        self.lan_host = lan_host
        self.devices = P.Devices(self.dir / "secrets.json")
        self.guard = P.PairGuard()
        self.fp = ""
        self.clients: set[Client] = set()
        self.servers: list[asyncio.AbstractServer] = []
        self.beacon: asyncio.DatagramTransport | None = None
        self.tunnel: asyncio.subprocess.Process | None = None
        self.tunnel_task: asyncio.Task | None = None
        self.ticket = ""
        self.peers: dict[int, dict] = {}
        self.played: dict[int, tuple[Client, asyncio.Future]] = {}
        self.stopping = False
        self.on_status: Callable[[], None] | None = None

    # ------------------------------------------------------------------ запуск
    async def start(self) -> None:
        self.fp = await asyncio.to_thread(P.ensure_cert, self.dir)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(self.dir / "cert.pem", self.dir / "key.pem")
        self.ctx = ctx
        self._allow_file()
        self.servers.append(await asyncio.start_server(
            lambda r, w: self._conn(r, w, "lan"), self.lan_host, self.lan_port, ssl=ctx,
            ssl_handshake_timeout=HELLO_TIMEOUT))
        self.servers.append(await asyncio.start_server(
            lambda r, w: self._conn(r, w, "tunnel"), "127.0.0.1", self.tunnel_port, ssl=ctx,
            ssl_handshake_timeout=HELLO_TIMEOUT))
        if self.beacon_port:
            loop = asyncio.get_running_loop()
            try:
                self.beacon, _ = await loop.create_datagram_endpoint(
                    lambda: _Beacon(self), local_addr=("0.0.0.0", self.beacon_port),
                    allow_broadcast=True)
            except OSError as e:
                log.warning("UDP-маяк не поднялся: %s", e)
        if self.devices.internet:
            self._start_tunnel()
        log.info("телефон: жду на :%d (устройств %d, %s)", self.lan_port,
                 len(self.devices.devices), "везде" if self.devices.internet else "только дома")

    async def stop(self) -> None:
        self.stopping = True
        for s in self.servers:
            s.close()
        for c in list(self.clients):
            c.close()
        if self.beacon:
            self.beacon.close()
        await self._stop_tunnel()

    # ------------------------------------------------------------------ соединения
    async def _conn(self, reader, writer, via: str) -> None:
        c = Client(self, reader, writer, via)
        try:
            sock = writer.get_extra_info("socket")
            if sock is not None:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        try:
            kind, data = await asyncio.wait_for(P.read_frame(reader, authed=False), HELLO_TIMEOUT)
            req = json.loads(data.decode("utf-8")) if kind == P.KIND_JSON else None
            if not isinstance(req, dict):
                raise P.ProtocolError("ожидался hello")
            op = req.get("op")
            if op == "pair":
                await self._pair(c, req)
                return
            if op != "hello":
                raise P.ProtocolError("ожидался hello")
            dev = self.devices.verify(req.get("token"))
            if dev is None:
                log.warning("телефон: вход отклонён (%s, %s) — неизвестный токен", via,
                            c.addr if via == "lan" else "туннель")
                writer.write(P.json_frame({"type": "error", "code": "unauthorized"}))
                await writer.drain()
                return
            c.device = dev
            c.fresh = bool(req.get("fresh"))
            node = req.get("node_id")
            if via == "lan" and P.valid_node(node) and self.devices.set_node(dev["id"], node):
                self._allow_file()               # узел телефона — в список туннеля
                log.info("телефон «%s»: узел iroh записан", dev["name"])
        except (asyncio.TimeoutError, asyncio.IncompleteReadError, ConnectionError, OSError,
                ValueError, P.ProtocolError, ssl.SSLError) as e:
            log.info("телефон: соединение до входа закрыто (%s)", type(e).__name__)
            self._close_writer(writer)
            return
        except Exception:  # noqa: BLE001
            log.exception("телефон: вход")
            self._close_writer(writer)
            return
        self.clients.add(c)
        c.sender = asyncio.create_task(c._send_loop())
        c.send({"type": "welcome", "device": dev["id"], "name": dev["name"], "fp": self.fp,
                "internet": self.devices.internet, "ticket": self.ticket or None})
        log.info("телефон «%s» на связи (%s%s)", dev["name"], "дома" if via == "lan" else "интернет",
                 ", приложение запущено заново" if c.fresh else "")
        try:
            self.on_hello(c)
        except Exception:  # noqa: BLE001
            log.exception("телефон: on_hello")
        await self._read_loop(c)

    async def _read_loop(self, c: Client) -> None:
        watchdog = asyncio.create_task(self._watchdog(c))
        try:
            while c.alive:
                kind, data = await P.read_frame(c.reader, authed=True)
                c.last_rx = time.monotonic()
                if kind == P.KIND_AUDIO:
                    self.on_audio(c, data)
                    continue
                try:
                    cmd = json.loads(data.decode("utf-8"))
                except ValueError:
                    continue
                if not isinstance(cmd, dict):
                    continue
                if cmd.get("cmd") == "ping":
                    c.send({"type": "pong"})
                    continue
                if cmd.get("cmd") == "played":
                    self._played(c, cmd.get("sid"))
                    continue
                asyncio.create_task(self._command(c, cmd))
        except (asyncio.IncompleteReadError, ConnectionError, OSError, ssl.SSLError):
            pass
        except P.ProtocolError as e:
            log.warning("телефон «%s»: %s — рву соединение", c.device and c.device["name"], e)
        finally:
            watchdog.cancel()
            c.close()

    async def _command(self, c: Client, cmd: dict) -> None:
        try:
            await self.on_command(c, cmd)
        except Exception:  # noqa: BLE001
            log.exception("телефон: команда %s", cmd.get("cmd"))

    async def _watchdog(self, c: Client) -> None:
        while c.alive:
            await asyncio.sleep(10)
            if time.monotonic() - c.last_rx > IDLE_TIMEOUT:
                log.info("телефон «%s»: тишина %d с — связь потеряна", c.device["name"], IDLE_TIMEOUT)
                c.close()
                return

    @staticmethod
    def _close_writer(writer) -> None:
        try:
            writer.close()
        except Exception:  # noqa: BLE001
            pass

    def _gone(self, c: Client) -> None:
        if c not in self.clients:
            return
        self.clients.discard(c)
        for sid, (cl, fut) in list(self.played.items()):
            if cl is c and not fut.done():
                fut.set_result(False)
        log.info("телефон «%s» отключился", c.device["name"] if c.device else "?")
        try:
            self.on_gone(c)
        except Exception:  # noqa: BLE001
            log.exception("телефон: on_gone")

    # ------------------------------------------------------------------ сопряжение
    def new_pair_code(self) -> dict:
        code = self.guard.new_code()
        host = P.lan_address()
        return {"code": code, "host": host, "port": self.lan_port, "fp": self.fp,
                "ttl_min": P.PAIR_TTL_S // 60,
                "qr": json.dumps({"heather": 1, "host": host, "port": self.lan_port,
                                  "code": code, "fp": self.fp}, separators=(",", ":"))}

    async def _pair(self, c: Client, req: dict) -> None:
        w = c.writer
        if c.via != "lan":
            reason = "tunnel"
        else:
            ok, reason = self.guard.check(c.addr, req.get("code"))
            if ok:
                token, dev = self.devices.add(req.get("name"), str(req.get("node_id") or ""))
                self._allow_file()
                log.info("телефон «%s» сопряжён", dev["name"])
                w.write(P.json_frame({"type": "paired", "token": token, "device": dev["id"],
                                      "fp": self.fp, "internet": self.devices.internet,
                                      "ticket": self.ticket or None, "port": self.lan_port}))
                await w.drain()
                self._close_writer(w)
                if self.on_status:
                    self.on_status()
                return
        log.warning("телефон: сопряжение отклонено (%s, %s)", c.addr, reason)
        w.write(P.json_frame({"type": "error", "code": "pair_" + reason,
                              "text": P.PAIR_ERRORS.get(reason, reason)}))
        await w.drain()
        self._close_writer(w)

    def revoke(self, dev_id: str) -> dict | None:
        dev = self.devices.revoke(dev_id)
        if dev is None:
            return None
        self._allow_file()
        for c in list(self.clients):
            if c.dev_id == dev_id:
                c.send({"type": "revoked"})
                c.close(flush=True)
        if self.tunnel is not None:              # сбросить живое p2p-соединение отозванного
            asyncio.get_running_loop().create_task(self._restart_tunnel())
        log.info("телефон «%s» отозван", dev["name"])
        return dev

    # ------------------------------------------------------------------ рассылка
    def broadcast(self, obj: dict) -> None:
        if not self.clients:
            return
        data = P.json_frame(obj)
        for c in list(self.clients):
            c.send_raw(data)

    def device_client(self, dev_id: str) -> Client | None:
        best = None
        for c in self.clients:
            if c.dev_id == dev_id and c.alive and (best is None or c.cid > best.cid):
                best = c
        return best

    def send_device(self, dev_id: str, obj: dict) -> None:
        for c in list(self.clients):
            if c.dev_id == dev_id:
                c.send(obj)

    # ------------------------------------------------------------------ файлы
    async def send_file(self, c: Client, rid: int, path: Path, meta: dict) -> None:
        """Файл кусками F: 4 байта номера запроса + данные; в конце JSON file_end."""
        try:
            with open(path, "rb") as f:
                while True:
                    chunk = await asyncio.to_thread(f.read, FILE_CHUNK)
                    if not chunk:
                        break
                    await c.put(P.frame(P.KIND_FILE, struct.pack(">I", rid) + chunk))
        except ConnectionError:
            return
        except OSError as e:
            c.send({"type": "file_error", "rid": rid, "text": f"не прочитался: {e.strerror}"})
            return
        try:
            await c.put(P.json_frame({"type": "file_end", "rid": rid, **meta}))
        except ConnectionError:
            return

    # ------------------------------------------------------------------ её голос
    def _expect_played(self, c: Client, sid: int) -> asyncio.Future:
        fut = asyncio.get_running_loop().create_future()
        self.played[sid] = (c, fut)
        return fut

    def _played(self, c: Client, sid) -> None:
        item = self.played.get(sid) if isinstance(sid, int) else None
        if item and item[0] is c and not item[1].done():
            item[1].set_result(True)

    def _forget_played(self, sid: int) -> None:
        item = self.played.pop(sid, None)
        if item and not item[1].done():
            item[1].set_result(False)

    def player(self, dev_id: str) -> PhonePlayer:
        return PhonePlayer(self, dev_id)

    # ------------------------------------------------------------------ туннель
    def _allow_file(self) -> None:
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            os.chmod(self.dir, 0o700)
            P.write_allow_file(self.dir / "allow.txt", self.devices.allowed_nodes())
        except OSError as e:
            log.error("список узлов туннеля не записан: %s", e)

    def set_internet(self, on: bool) -> None:
        if on == self.devices.internet:
            return
        self.devices.set_internet(on)
        log.info("связь с телефоном: %s", "везде (через интернет)" if on else "только дома")
        if on:
            self._start_tunnel()
        else:
            tunnelled = [c for c in self.clients if c.via == "tunnel"]
            for c in tunnelled:
                c.send({"type": "net", "net": "home"})
                c.close(flush=True)
            asyncio.get_running_loop().create_task(self._stop_tunnel(NET_NOTICE_S if tunnelled else 0))

    def relay_urls(self) -> list[str]:
        try:
            d = json.loads((config.ROOT / "config" / "phone.json").read_text("utf-8"))
            urls = d.get("relay_urls", [])
            return [u for u in urls if isinstance(u, str) and u.startswith(("https://", "http://"))]
        except (OSError, ValueError, AttributeError):
            return []

    def _start_tunnel(self) -> None:
        if self.tunnel_task is None or self.tunnel_task.done():
            self.tunnel_task = asyncio.get_running_loop().create_task(self._tunnel_loop())

    async def _tunnel_loop(self) -> None:
        while self.devices.internet and not self.stopping:
            if not self.tunnel_bin.exists():
                log.error("связь «везде» выбрана, но нет %s — собери tunnel/", self.tunnel_bin)
                return
            args = [str(self.tunnel_bin), "listen", "--target", f"127.0.0.1:{self.tunnel_port}",
                    "--secret-file", str(self.dir / "iroh.key"),
                    "--allow-file", str(self.dir / "allow.txt")]
            for u in self.relay_urls():
                args += ["--relay-url", u]
            env = {k: v for k, v in os.environ.items() if k not in config.SECRET_ENV_KEYS}
            try:
                proc = await asyncio.create_subprocess_exec(
                    *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                    stdin=asyncio.subprocess.DEVNULL, env=env, preexec_fn=_pdeathsig)
            except OSError as e:
                log.error("туннель не запустился: %s", e)
                return
            self.tunnel = proc
            try:
                assert proc.stdout
                while True:
                    line = await proc.stdout.readline()
                    if not line:
                        break
                    self._tunnel_event(line)
                await proc.wait()
            finally:
                if self.tunnel is proc:
                    self.tunnel = None
                self.ticket = ""
                self.peers.clear()
                self._status_changed()
            if not self.devices.internet or self.stopping:
                return
            log.warning("туннель завершился (код %s) — перезапуск через 3 с", proc.returncode)
            await asyncio.sleep(3)

    def _tunnel_event(self, line: bytes) -> None:
        try:
            ev = json.loads(line)
        except ValueError:
            return
        e = ev.get("event")
        if e == "ready":
            self.ticket = str(ev.get("ticket") or "")
            log.info("туннель готов (узел %s…)", str(ev.get("node_id", ""))[:12])
            self.broadcast({"type": "ticket", "ticket": self.ticket})
        elif e == "conn":
            self.peers[ev.get("id")] = {"path": None}
        elif e == "path":
            self.peers.setdefault(ev.get("id"), {})["path"] = ev.get("path")
            log.info("туннель: путь %s, %s мс", ev.get("path"), ev.get("rtt_ms"))
        elif e == "close":
            self.peers.pop(ev.get("id"), None)
        self._status_changed()

    async def _stop_tunnel(self, delay: float = 0) -> None:
        if delay:
            await asyncio.sleep(delay)
            if self.devices.internet:            # за это время снова выбрали «везде»
                return
        t, self.tunnel_task = self.tunnel_task, None
        p, self.tunnel = self.tunnel, None
        if p is not None and p.returncode is None:
            try:
                p.terminate()
                await asyncio.wait_for(p.wait(), 3)
            except (ProcessLookupError, asyncio.TimeoutError):
                try:
                    p.kill()
                except ProcessLookupError:
                    pass
        if t is not None:
            t.cancel()
        self.ticket = ""
        self.peers.clear()

    async def _restart_tunnel(self) -> None:
        await self._stop_tunnel()
        if self.devices.internet and not self.stopping:
            self._start_tunnel()

    def _status_changed(self) -> None:
        if self.on_status:
            try:
                self.on_status()
            except Exception:  # noqa: BLE001
                log.exception("телефон: on_status")

    def status(self) -> dict:
        paths = [p.get("path") for p in self.peers.values() if p.get("path")]
        return {"internet": self.devices.internet, "paired": len(self.devices.devices),
                "online": len({c.dev_id for c in self.clients}),
                "tunnel": bool(self.ticket), "paths": paths}


class _Beacon(asyncio.DatagramProtocol):
    """«HEATHER?» из частной сети → где нас искать. Наружу (публичные адреса) — молчание."""

    def __init__(self, server: PhoneServer):
        self.server = server
        self.transport = None

    def connection_made(self, transport) -> None:
        self.transport = transport

    def datagram_received(self, data: bytes, addr) -> None:
        if data.strip() != b"HEATHER?" or not P.is_private(addr[0]):
            return
        # net — подсказка телефону, каким путём идти (ничего не открывает: вход всё равно по
        # токену и отпечатку)
        reply = json.dumps({"heather": 1, "port": self.server.lan_port, "fp": self.server.fp,
                            "net": "everywhere" if self.server.devices.internet else "home",
                            }).encode()
        try:
            self.transport.sendto(reply, addr)
        except OSError:
            pass
