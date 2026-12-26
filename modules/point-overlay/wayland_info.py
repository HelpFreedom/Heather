"""Мониторы и окна из Wayland — коротким запросом, без снимков.

  wl_output v4               — имя монитора (DP-2, eDP-1, HDMI-A-2), режим, поворот;
  xdg-output                 — логическое место и размер монитора (с учётом масштаба и поворота);
  dwl-ipc v2                 — какой монитор активен, что в фокусе и полноэкранное ли оно;
  ext-foreign-toplevel-list  — идентификаторы окон (для grim -T, если снимок монитора чёрный).

Если Wayland-запрос не удался — запасной путь: `wlr-randr --json` (без «активного монитора»).
"""

from __future__ import annotations

import json
import subprocess
import threading

from geometry import Monitor

_ODD = {"90", "270", "flipped-90", "flipped-270", 1, 3, 5, 7}


def _query_wayland(with_toplevels: bool) -> dict:
    from pywayland.client import Display
    from pywayland.protocol.wayland import WlOutput
    from pywayland.protocol.xdg_output_unstable_v1 import ZxdgOutputManagerV1

    from protocols.dwl_ipc_unstable_v2 import ZdwlIpcManagerV2

    d = Display()
    d.connect()
    try:
        reg = d.get_registry()
        outs: dict[int, dict] = {}
        g: dict = {}
        tops: list[dict] = []

        def on_global(registry, gid, interface, version):
            if interface == "wl_output":
                wo = registry.bind(gid, WlOutput, min(version, 4))
                o = {"wl": wo, "name": "", "mode": (0, 0), "transform": 0, "scale": 1,
                     "pos": None, "size": None, "active": False, "fullscreen": False,
                     "appid": "", "title": ""}

                def on_mode(_p, flags, w, h, _refresh, o=o):
                    if flags & 1:            # current
                        o["mode"] = (w, h)

                def on_geometry(_p, _x, _y, _pw, _ph, _sub, _make, _model, transform, o=o):
                    o["transform"] = transform

                def on_scale(_p, f, o=o):
                    o["scale"] = f

                def on_name(_p, name, o=o):
                    o["name"] = name

                wo.dispatcher["mode"] = on_mode
                wo.dispatcher["geometry"] = on_geometry
                wo.dispatcher["scale"] = on_scale
                wo.dispatcher["name"] = on_name
                outs[gid] = o
            elif interface == "zxdg_output_manager_v1" and "xdg" not in g:
                g["xdg"] = registry.bind(gid, ZxdgOutputManagerV1, min(version, 3))
            elif interface == "zdwl_ipc_manager_v2" and "ipc" not in g:
                g["ipc"] = registry.bind(gid, ZdwlIpcManagerV2, min(version, 2))
            elif interface == "ext_foreign_toplevel_list_v1" and with_toplevels and "tl" not in g:
                from pywayland.protocol.ext_foreign_toplevel_list_v1 import (
                    ExtForeignToplevelListV1)
                g["tl"] = registry.bind(gid, ExtForeignToplevelListV1, 1)

        reg.dispatcher["global"] = on_global
        d.roundtrip()
        for o in outs.values():
            if "xdg" in g:
                xo = g["xdg"].get_xdg_output(o["wl"])

                def on_pos(_p, x, y, o=o):
                    o["pos"] = (x, y)

                def on_size(_p, w, h, o=o):
                    o["size"] = (w, h)

                xo.dispatcher["logical_position"] = on_pos
                xo.dispatcher["logical_size"] = on_size
            if "ipc" in g:
                io = g["ipc"].get_output(o["wl"])

                def setter(key, conv, o=o):
                    def fn(_p, value):
                        o[key] = conv(value)
                    return fn

                io.dispatcher["active"] = setter("active", bool)
                io.dispatcher["fullscreen"] = setter("fullscreen", bool)
                io.dispatcher["appid"] = setter("appid", str)
                io.dispatcher["title"] = setter("title", str)
        if "tl" in g:
            def on_toplevel(_list, handle):
                t = {"identifier": "", "app_id": "", "title": ""}

                def put(key, t=t):
                    def fn(_p, value):
                        t[key] = value
                    return fn

                handle.dispatcher["identifier"] = put("identifier")
                handle.dispatcher["app_id"] = put("app_id")
                handle.dispatcher["title"] = put("title")
                tops.append(t)

            g["tl"].dispatcher["toplevel"] = on_toplevel
        d.roundtrip()
        d.roundtrip()
        monitors = []
        for o in outs.values():
            if not o["name"]:
                continue
            mw, mh = o["mode"]
            if o["transform"] in _ODD:
                mw, mh = mh, mw
            scale = float(o["scale"] or 1)
            if o["size"] and o["size"][0] > 0 and o["size"][1] > 0:
                lw, lh = o["size"]
                if mw > 0:
                    scale = mw / lw          # настоящий (в т. ч. дробный) масштаб
            else:
                lw, lh = round(mw / scale), round(mh / scale)
            x, y = o["pos"] or (0, 0)
            if lw <= 0 or lh <= 0:
                continue
            monitors.append(Monitor(name=o["name"], x=x, y=y, width=lw, height=lh,
                                    scale=round(scale, 4), active=o["active"],
                                    fullscreen=o["fullscreen"], appid=o["appid"],
                                    title=o["title"]))
        return {"monitors": sorted(monitors, key=lambda m: (m.x, m.y)), "toplevels": tops,
                "has_ipc": "ipc" in g}
    finally:
        try:
            d.disconnect()
        except Exception:
            pass


def parse_wlr_randr(text: str) -> list[Monitor]:
    """Вывод `wlr-randr --json` → мониторы (только включённые)."""
    out = []
    for o in json.loads(text):
        if not isinstance(o, dict) or not o.get("enabled"):
            continue
        mode = next((m for m in o.get("modes") or [] if m.get("current")), None)
        if not mode:
            continue
        w, h = int(mode["width"]), int(mode["height"])
        if str(o.get("transform", "normal")) in _ODD:
            w, h = h, w
        scale = float(o.get("scale") or 1.0)
        pos = o.get("position") or {}
        out.append(Monitor(name=str(o.get("name", "")), x=int(pos.get("x", 0)),
                           y=int(pos.get("y", 0)), width=round(w / scale),
                           height=round(h / scale), scale=scale))
    return sorted(out, key=lambda m: (m.x, m.y))


def query(timeout: float = 3.0, with_toplevels: bool = False, run=subprocess.run) -> dict:
    """{"monitors": [Monitor], "toplevels": [...], "has_ipc": bool}. Не дольше timeout:
    композитор не ответил — запасной путь через wlr-randr; и он не вышел — пустой список."""
    box: dict = {}

    def work():
        try:
            box["res"] = _query_wayland(with_toplevels)
        except Exception as e:        # нет Wayland, нет pywayland, нет протокола
            box["err"] = e

    t = threading.Thread(target=work, daemon=True)
    t.start()
    t.join(timeout)
    res = box.get("res")
    if res and res["monitors"]:
        return res
    try:
        r = run(["wlr-randr", "--json"], capture_output=True, text=True, timeout=timeout)
        if r.returncode == 0:
            return {"monitors": parse_wlr_randr(r.stdout), "toplevels": [], "has_ipc": False}
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        pass
    return {"monitors": [], "toplevels": [], "has_ipc": False}


def find_toplevel(toplevels: list[dict], appid: str, title: str) -> str | None:
    """Идентификатор окна по app_id и заголовку (как их видит dwl-ipc на мониторе)."""
    if not appid and not title:
        return None
    exact = [t for t in toplevels if t.get("app_id") == appid and t.get("title") == title]
    if len(exact) >= 1:
        return exact[0].get("identifier") or None
    same_app = [t for t in toplevels if appid and t.get("app_id") == appid]
    if len(same_app) == 1:
        return same_app[0].get("identifier") or None
    return None
