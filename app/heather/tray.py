"""Иконка в трее waybar: StatusNotifierItem по D-Bus (без сторонних библиотек, через Gio).

Иконка — её лицо в круге и мини-точки:
    снизу справа — режим (текст / голосовой разговор / голос и текст / тишина);
    сверху слева — КРАСНАЯ, пока открыт микрофон (голосовой разговор). Её нельзя скрыть:
    она рисуется по состоянию процесса ушей, а не по режиму или настройке;
    сверху справа — красная с числом, если есть непрочитанное, иначе янтарная, пока она
    думает или работает.
Левый клик — Activate (веер), правый — ContextMenu (сразу чат), средний — SecondaryActivate.
Если waybar перезапустится, иконка зарегистрируется заново (следим за StatusNotifierWatcher).

Только главный поток GTK.
"""

from __future__ import annotations

import logging
import os
from typing import Callable

from gi.repository import Gio, GLib
from PIL import Image, ImageDraw, ImageFont

log = logging.getLogger("heather.tray")

XML = """
<node>
  <interface name="org.kde.StatusNotifierItem">
    <property name="Category" type="s" access="read"/>
    <property name="Id" type="s" access="read"/>
    <property name="Title" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="WindowId" type="i" access="read"/>
    <property name="IconName" type="s" access="read"/>
    <property name="IconPixmap" type="a(iiay)" access="read"/>
    <property name="OverlayIconName" type="s" access="read"/>
    <property name="AttentionIconName" type="s" access="read"/>
    <property name="ToolTip" type="(sa(iiay)ss)" access="read"/>
    <property name="ItemIsMenu" type="b" access="read"/>
    <property name="Menu" type="o" access="read"/>
    <method name="ContextMenu"><arg name="x" type="i" direction="in"/><arg name="y" type="i" direction="in"/></method>
    <method name="Activate"><arg name="x" type="i" direction="in"/><arg name="y" type="i" direction="in"/></method>
    <method name="SecondaryActivate"><arg name="x" type="i" direction="in"/><arg name="y" type="i" direction="in"/></method>
    <method name="Scroll"><arg name="delta" type="i" direction="in"/><arg name="orientation" type="s" direction="in"/></method>
    <signal name="NewTitle"/>
    <signal name="NewIcon"/>
    <signal name="NewAttentionIcon"/>
    <signal name="NewOverlayIcon"/>
    <signal name="NewToolTip"/>
    <signal name="NewStatus"><arg name="status" type="s"/></signal>
  </interface>
</node>
"""

MODE_COLORS = {
    "text": (106, 138, 209),     # переопределяется акцентом pywal
    "voice": (123, 216, 143),
    "walk": (123, 216, 143),
    "both": (199, 146, 234),
    "silence": (110, 116, 130),
}
MODE_TITLES = {"text": "только текст", "voice": "голосовой разговор", "both": "голос и текст",
               "walk": "прогулка (разговор с телефона)", "silence": "тишина"}
MIC_COLOR = (235, 64, 52)
SIZES = (16, 22, 32, 48, 64)
FONT = "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf"
PATH = "/StatusNotifierItem"


def _hex(c: str, fallback):
    try:
        c = c.lstrip("#")
        return tuple(int(c[i:i + 2], 16) for i in (0, 2, 4))
    except (ValueError, AttributeError):
        return fallback


class Tray:
    def __init__(self, portrait: str, on_activate: Callable, on_context: Callable,
                 on_secondary: Callable):
        self.on_activate = on_activate
        self.on_context = on_context
        self.on_secondary = on_secondary
        self.mode = "text"
        self.unread = 0
        self.busy = False
        self.mic = False
        self.accent = MODE_COLORS["text"]
        self.ring = (66, 82, 123)
        self._face = self._load_face(portrait)
        self._pixmaps = self._render()
        self.bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self.name = f"org.kde.StatusNotifierItem-{os.getpid()}-1"
        node = Gio.DBusNodeInfo.new_for_xml(XML)
        self._reg_id = self.bus.register_object(PATH, node.interfaces[0], self._on_call,
                                                self._on_get, None)
        Gio.bus_own_name_on_connection(self.bus, self.name, Gio.BusNameOwnerFlags.NONE,
                                       None, None)
        Gio.bus_watch_name_on_connection(self.bus, "org.kde.StatusNotifierWatcher",
                                         Gio.BusNameWatcherFlags.NONE,
                                         self._on_watcher, None)

    # --- регистрация у waybar ---
    def _on_watcher(self, _conn, _name, _owner):
        self.bus.call("org.kde.StatusNotifierWatcher", "/StatusNotifierWatcher",
                      "org.kde.StatusNotifierWatcher", "RegisterStatusNotifierItem",
                      GLib.Variant("(s)", (self.name,)), None, Gio.DBusCallFlags.NONE, 3000,
                      None, self._registered)

    def _registered(self, conn, res):
        try:
            conn.call_finish(res)
            log.info("иконка в трее зарегистрирована")
        except GLib.Error as e:
            log.warning("трей не принял иконку: %s", e.message)

    # --- D-Bus ---
    def _on_call(self, _conn, _sender, _path, _iface, method, params, invocation):
        x, y = (params.unpack() + (0, 0))[:2] if method != "Scroll" else (0, 0)
        invocation.return_value(None)
        if method == "Activate":
            GLib.idle_add(lambda: (self.on_activate(x, y), False)[1])
        elif method == "ContextMenu":
            GLib.idle_add(lambda: (self.on_context(x, y), False)[1])
        elif method == "SecondaryActivate":
            GLib.idle_add(lambda: (self.on_secondary(x, y), False)[1])

    def _on_get(self, _conn, _sender, _path, _iface, prop):
        if prop == "Category":
            return GLib.Variant("s", "ApplicationStatus")
        if prop == "Id":
            return GLib.Variant("s", "heather")
        if prop == "Title":
            return GLib.Variant("s", "Хизер")
        if prop == "Status":
            return GLib.Variant("s", "NeedsAttention" if self.unread else "Active")
        if prop == "WindowId":
            return GLib.Variant("i", 0)
        if prop in ("IconName", "OverlayIconName", "AttentionIconName"):
            return GLib.Variant("s", "")
        if prop == "IconPixmap":
            return GLib.Variant("a(iiay)", self._pixmaps)
        if prop == "ToolTip":
            return GLib.Variant("(sa(iiay)ss)", ("", [], "Хизер", self._tooltip()))
        if prop == "ItemIsMenu":
            return GLib.Variant("b", False)
        if prop == "Menu":
            return GLib.Variant("o", "/NO_DBUSMENU")
        return None

    def _emit(self, signal: str, params=None) -> None:
        try:
            self.bus.emit_signal(None, PATH, "org.kde.StatusNotifierItem", signal, params)
        except GLib.Error as e:
            log.debug("сигнал %s: %s", signal, e.message)

    def _tooltip(self) -> str:
        parts = [f"режим: {MODE_TITLES.get(self.mode, self.mode)}"]
        if self.mic:
            parts.append("🎙 микрофон открыт — Хизер слушает")
        if self.unread:
            parts.append(f"непрочитанных: {self.unread}")
        if self.busy:
            parts.append("думает…")
        return "\n".join(parts)

    # --- состояние ---
    def update(self, mode: str | None = None, unread: int | None = None,
               busy: bool | None = None, colors: dict | None = None,
               mic: bool | None = None) -> None:
        changed = False
        for attr, val in (("mode", mode), ("unread", unread), ("busy", busy), ("mic", mic)):
            if val is not None and getattr(self, attr) != val:
                setattr(self, attr, val)
                changed = True
        if colors:
            accent = _hex(colors.get("color5", ""), self.accent)
            ring = _hex(colors.get("color1", ""), self.ring)
            if (accent, ring) != (self.accent, self.ring):
                self.accent, self.ring = accent, ring
                changed = True
        if changed:
            self._pixmaps = self._render()
            self._emit("NewIcon")
            self._emit("NewToolTip")
            self._emit("NewStatus", GLib.Variant("(s)", ("NeedsAttention" if self.unread else "Active",)))

    # --- рисование ---
    @staticmethod
    def _load_face(path: str) -> Image.Image:
        img = Image.open(path).convert("RGBA")
        w, h = img.size
        # лицо на портрете — по центру чуть выше середины; квадрат ~55% кадра
        side = int(min(w, h) * 0.56)
        cx, cy = w // 2, int(h * 0.47)
        box = (max(cx - side // 2, 0), max(cy - side // 2, 0))
        return img.crop((box[0], box[1], box[0] + side, box[1] + side)).resize((256, 256), Image.LANCZOS)

    def _render(self) -> list:
        out = []
        for size in SIZES:
            img = self._render_one(size)
            argb = bytearray()
            for r, g, b, a in img.getdata():
                argb += bytes((a, r, g, b))      # ARGB32, сетевой порядок байт
            out.append((size, size, bytes(argb)))
        return out

    def _render_one(self, size: int) -> Image.Image:
        k = 4                                   # рисуем крупнее и уменьшаем — сглаживание
        S = size * k
        canvas = Image.new("RGBA", (S, S), (0, 0, 0, 0))
        face = self._face.resize((S, S), Image.LANCZOS)
        mask = Image.new("L", (S, S), 0)
        ImageDraw.Draw(mask).ellipse((0, 0, S - 1, S - 1), fill=255)
        canvas.paste(face, (0, 0), mask)
        d = ImageDraw.Draw(canvas)
        ring_w = max(k, int(S * 0.06))
        d.ellipse((0, 0, S - 1, S - 1), outline=self.ring + (255,), width=ring_w)
        dot = int(S * 0.36)
        edge = int(S * 0.06)
        # режим — снизу справа
        mc = self.accent if self.mode == "text" else MODE_COLORS.get(self.mode, self.accent)
        x0, y0 = S - dot, S - dot
        d.ellipse((x0 - edge, y0 - edge, S - 1, S - 1), fill=(13, 13, 18, 255))
        d.ellipse((x0, y0, S - 1 - edge // 2, S - 1 - edge // 2), fill=mc + (255,))
        # непрочитанное / думает — сверху справа
        if self.unread or self.busy:
            big = int(S * 0.46) if self.unread else dot
            x0 = S - big
            d.ellipse((x0 - edge, -edge, S - 1 + edge, big + edge), fill=(13, 13, 18, 255))
            color = (224, 86, 107) if self.unread else (242, 184, 75)
            d.ellipse((x0, 0, S - 1, big), fill=color + (255,))
            if self.unread:
                txt = str(self.unread) if self.unread < 10 else "9+"
                try:
                    font = ImageFont.truetype(FONT, int(big * (0.78 if len(txt) == 1 else 0.6)))
                except OSError:
                    font = ImageFont.load_default()
                d.text((x0 + big / 2, big / 2 + 1), txt, fill=(255, 255, 255, 255), font=font,
                       anchor="mm")
        # микрофон открыт — сверху слева, рисуется последним (поверх всего)
        if self.mic:
            m = max(int(S * 0.36), 3 * k)
            d.ellipse((-edge, -edge, m + edge, m + edge), fill=(13, 13, 18, 255))
            d.ellipse((0, 0, m, m), fill=MIC_COLOR + (255,))
            w = max(k, int(m * 0.16))                    # белая «капсула» микрофона внутри
            cx, cy = m / 2, m / 2
            d.rounded_rectangle((cx - m * 0.13, cy - m * 0.30, cx + m * 0.13, cy + m * 0.08),
                                radius=m * 0.13, fill=(255, 255, 255, 255))
            d.arc((cx - m * 0.24, cy - m * 0.22, cx + m * 0.24, cy + m * 0.20), 20, 160,
                  fill=(255, 255, 255, 255), width=max(1, w // 2))
            d.line((cx, cy + m * 0.20, cx, cy + m * 0.30), fill=(255, 255, 255, 255),
                   width=max(1, w // 2))
        return canvas.resize((size, size), Image.LANCZOS)
