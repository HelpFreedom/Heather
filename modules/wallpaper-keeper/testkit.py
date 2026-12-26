"""Общее для тестов: временный «дом» с поддельными awww, wallpaper.sh и magick.

Поддельные программы — маленькие python-скрипты; что «на экране», хранится в файле
fake/screen. Управление сбоями — файлами-флагами в fake/ (script_fail, script_noop, …).
Настоящие экран, Wayland, сеть и демон не нужны.

Поддельный wallpaper.sh без файла-аргумента НЕ выбирает случайные обои: он оставляет метку
fake/script_without_arg и падает, а Home.cleanup() (его зовёт tearDown каждого теста) по этой
метке валит тест. Так любой вызов скрипта без аргумента в любом тесте — красный тест.
"""

from __future__ import annotations

import os
import shutil
import socket
import struct
import sys
import tempfile
import time
import zlib
from datetime import datetime
from pathlib import Path

from core import Keeper, Paths, session_env

OUTPUTS = ("eDP-1", "HDMI-A-2", "DP-2")

AWWW = r'''#!PY
import os, sys
fake = os.environ["FAKE_DIR"]
screen = os.path.join(fake, "screen")
def log(*a):
    with open(os.path.join(fake, "calls"), "a") as f:
        f.write("awww " + " ".join(a) + "\n")
args = sys.argv[1:]
log(*args)
if os.path.exists(os.path.join(fake, "awww_down")):
    print("daemon not running", file=sys.stderr); sys.exit(1)
if args and args[0] == "query":
    cur = open(screen).read().strip() if os.path.exists(screen) else ""
    for out, res in (("eDP-1", "1920x1080"), ("HDMI-A-2", "1080x1920"), ("DP-2", "1920x1080")):
        alt = os.path.join(fake, "screen_" + out)
        p = open(alt).read().strip() if os.path.exists(alt) else cur
        shown = ("image: " + p) if p else "color: 000000"
        print(f": {out}: {res}, scale: 1, currently displaying: {shown}")
    sys.exit(0)
if args and args[0] == "img":
    open(screen, "w").write(args[1])
    sys.exit(0)
sys.exit(2)
'''

SCRIPT = r'''#!PY
import os, sys, time
fake = os.environ["FAKE_DIR"]
with open(os.path.join(fake, "calls"), "a") as f:
    f.write("script " + " ".join(sys.argv[1:]) + "\n")
for k in os.environ:
    if "TOKEN" in k or "SECRET" in k or "KEY" in k.upper():
        open(os.path.join(fake, "leaked_env"), "a").write(k + "\n")
if os.path.exists(os.path.join(fake, "script_sleep")):
    time.sleep(30)
arg = sys.argv[1] if len(sys.argv) > 1 else None
if not arg:
    open(os.path.join(fake, "script_without_arg"), "a").write(repr(sys.argv) + "\n")
    print("wallpaper.sh вызван без файла: так нельзя", file=sys.stderr); sys.exit(97)
if os.path.exists(os.path.join(fake, "script_fail_once_for")):
    bad = open(os.path.join(fake, "script_fail_once_for")).read().strip()
    if arg == bad:
        print("wallpaper: pywal не справился", file=sys.stderr); sys.exit(1)
if os.path.exists(os.path.join(fake, "script_fail")) and arg != open(os.path.join(fake, "script_fail")).read().strip():
    print("wallpaper: pywal не справился", file=sys.stderr); sys.exit(1)
if not os.path.exists(os.path.join(fake, "script_noop")):
    target = arg
    if os.path.exists(os.path.join(fake, "script_other")):
        target = open(os.path.join(fake, "script_other")).read().strip()
    open(os.path.join(fake, "screen"), "w").write(target)
print("палитра готова")
'''

MAGICK = r'''#!PY
import os, struct, sys, shutil
fake = os.environ["FAKE_DIR"]
args = sys.argv[1:]
with open(os.path.join(fake, "calls"), "a") as f:
    f.write("magick " + " ".join(args) + "\n")
def path(spec):
    return spec.split(":", 1)[1] if ":" in spec else spec
def dims(p):
    d = open(p, "rb").read()
    if b"CORRUPT" in d:
        print(f"magick: Premature end of file `{p}'", file=sys.stderr); sys.exit(0)
    return struct.unpack(">II", d[16:24])
if args[0] == "identify":
    w, h = dims(path(args[-1]))
    print(f"{w} {h}")
    sys.exit(0)
if args[-1] == "info:":
    dims(path(args[0]))
    sd = open(os.path.join(fake, "stddev")).read().strip() if os.path.exists(os.path.join(fake, "stddev")) else "0.21"
    print(sd, end="")
    sys.exit(0)
if "-resize" in args and len(args) > 3:
    if os.path.exists(os.path.join(fake, "upscale_fail")):
        print("magick: no memory", file=sys.stderr); sys.exit(1)
    src, dst = path(args[0]), path(args[-1])
    w, h = dims(src)
    nw = int(args[args.index("-resize") + 1].rstrip("x"))
    nh = round(h * nw / w)
    data = bytearray(open(src, "rb").read())
    data[16:24] = struct.pack(">II", nw, nh)
    open(dst, "wb").write(bytes(data))
    sys.exit(0)
sys.exit(3)
'''


def png_bytes(w: int, h: int, extra: bytes = b"", chunks: tuple = ()) -> bytes:
    """PNG с правильной подписью и IHDR (пиксели не нужны поддельному magick)."""
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    body = chunk(b"IHDR", ihdr)
    for kind, data in chunks:
        body += chunk(kind, data)
    body += chunk(b"IDAT", zlib.compress(b"\x00" * 16 + extra)) + chunk(b"IEND", b"")
    return b"\x89PNG\r\n\x1a\n" + body


def ts(y, mo, d, h=12, mi=0) -> float:
    return datetime(y, mo, d, h, mi).timestamp()


class Clock:
    def __init__(self, t: float):
        self.t = t

    def __call__(self) -> float:
        return self.t


class Home:
    """Временный дом: heather/, ~/pix/wall/, state/ модуля, fake/ с поддельными программами."""

    def __init__(self, now: float | None = None):
        self.dir = Path(tempfile.mkdtemp(prefix="wk-test-"))
        self.heather = self.dir / "heather"
        self.gen = self.heather / "tmp" / "gen"
        self.media = self.heather / "media"
        self.walls = self.dir / "home" / "pix" / "wall"
        self.lib = self.walls / "heather"
        self.state = self.dir / "state"
        self.fake = self.dir / "fake"
        self.bin = self.dir / "bin"
        for p in (self.gen, self.media, self.walls, self.fake, self.bin):
            p.mkdir(parents=True)
        self.owner_wall = self.walls / "aaa-owner.jpg"
        self.owner_wall.write_bytes(b"\xff\xd8\xff" + b"0" * 100)
        (self.fake / "screen").write_text(str(self.owner_wall))
        self.awww = self._prog("awww", AWWW)
        self.script = self._prog("wallpaper.sh", SCRIPT)
        self.magick = self._prog("magick", MAGICK)
        self.wl = socket.socket(socket.AF_UNIX)          # «сеанс Wayland» для session_env
        self.wl.bind(str(self.dir / "wayland-test"))
        # секреты в окружении демона — session_env обязан их убрать (поддельный скрипт проверит)
        self.env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(self.dir / "home"),
                    "FAKE_DIR": str(self.fake),
                    "XDG_RUNTIME_DIR": str(self.dir), "WAYLAND_DISPLAY": "wayland-test",
                    "OPENAI_API_KEY": "sk-test", "GITHUB_TOKEN": "t", "POLZA_SECRET": "s"}
        self.clock = Clock(now if now is not None else ts(2026, 11, 16, 12, 0))
        self.recording = False
        self.paths = Paths(state=self.state, heather=self.heather, lib=self.lib, script=self.script,
                           awww=str(self.awww), magick=str(self.magick))
        self.keeper = Keeper(self.paths, clock=self.clock, recording=lambda: self.recording,
                             env_fn=lambda: session_env(dict(self.env)), sleep=lambda s: time.sleep(0.01),
                             verify_wait=0.3)

    def _prog(self, name: str, src: str) -> Path:
        p = self.bin / name
        p.write_text(src.replace("#!PY", "#!" + sys.executable, 1))
        p.chmod(0o755)
        return p

    def image(self, name: str = "pic.png", w: int = 2560, h: int = 1440, where: Path | None = None,
              data: bytes | None = None) -> Path:
        p = (where or self.gen) / name
        p.write_bytes(data if data is not None else png_bytes(w, h))
        return p

    def flag(self, name: str, text: str = "") -> None:
        (self.fake / name).write_text(text)

    def unflag(self, name: str) -> None:
        (self.fake / name).unlink(missing_ok=True)

    def screen(self) -> str:
        return (self.fake / "screen").read_text().strip()

    def calls(self) -> list[str]:
        p = self.fake / "calls"
        return p.read_text().splitlines() if p.exists() else []

    def advance(self, hours: float) -> None:
        self.clock.t += hours * 3600

    def script_calls(self) -> list[list[str]]:
        """Аргументы каждого вызова поддельного wallpaper.sh."""
        return [c.split(" ")[1:] for c in self.calls() if c == "script" or c.startswith("script ")]

    def no_arg_calls(self) -> list[str]:
        p = self.fake / "script_without_arg"
        bad = p.read_text().splitlines() if p.exists() else []
        return bad + [repr(a) for a in self.script_calls() if not a or a == [""]]

    def cleanup(self) -> None:
        """Убрать временный дом. Если wallpaper.sh хоть раз звали без файла — AssertionError
        (из tearDown это делает тест красным)."""
        bad = self.no_arg_calls() if self.fake.exists() else []
        self.wl.close()
        shutil.rmtree(self.dir, ignore_errors=True)
        if bad:
            raise AssertionError(f"wallpaper.sh вызван без файла-аргумента: {bad}")
